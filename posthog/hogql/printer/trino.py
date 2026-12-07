import re
import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from decimal import Decimal
from string import Formatter
from typing import TYPE_CHECKING, ClassVar, NoReturn

from posthog.hogql import ast
from posthog.hogql.constants import HogQLDialect
from posthog.hogql.database.direct_sql_table import DirectSQLTable
from posthog.hogql.database.direct_trino_table import DirectTrinoTable
from posthog.hogql.database.models import (
    DatabaseField,
    DecimalDatabaseField,
    UUIDDatabaseField,
    clickhouse_decimal_scale,
)
from posthog.hogql.database.s3_table import S3Table
from posthog.hogql.database.schema.numbers import NumbersTable
from posthog.hogql.database.trino_locator import missing_trino_locator_error_code, resolve_trino_table_locator
from posthog.hogql.database.trino_unnest_table import TrinoUnnestTable
from posthog.hogql.errors import ImpossibleASTError
from posthog.hogql.escape_sql import escape_trino_identifier, escape_trino_string
from posthog.hogql.functions import find_hogql_aggregation
from posthog.hogql.printer.postgres import PostgresPrinter
from posthog.hogql.printer.trino_date_arithmetic import DateOffset, date_moved_by_whole_days, date_offset
from posthog.hogql.printer.trino_functions import (
    TRINO_AGGREGATE_COMBINATORS,
    TRINO_ARRAY_INSERT_AGGREGATES,
    TRINO_DELTA_AGGREGATES,
    TRINO_EXACT_QUANTILES,
    TRINO_EXACT_WEIGHTED_MEDIANS,
    TRINO_FUNCTION_HANDLERS_LOWER,
    TRINO_FUNCTION_RENAMES_LOWER,
    TRINO_INTERSECTION_AGGREGATES,
    TRINO_MOVING_ARRAY_AGGREGATES,
    TRINO_PASSTHROUGH_FUNCTIONS,
    TRINO_QUANTILES,
    TRINO_STATISTICAL_AGGREGATES,
    TRINO_TUPLE_OPERATORS,
    TRINO_UNIQUE_ARRAY_AGGREGATES,
    TRINO_VECTOR_REWRITES,
    TRINO_WINDOW_ONLY_FUNCTIONS,
    array_indexes,
    bounded_sequence,
    ipv6_cidr_range_bound,
    trino_group_array,
)
from posthog.hogql.printer.trino_json import keys_and_values, keys_and_values_path, parse_keys_and_values_type
from posthog.hogql.printer.trino_lambda_aggregates import aggregates_to_hoist
from posthog.hogql.printer.types import JoinExprResponse
from posthog.hogql.transforms.trino.errors import TrinoLoweringError
from posthog.hogql.transforms.trino.expressions import constant_integer, expression_key
from posthog.hogql.transforms.trino.limits import MAX_TRINO_SQL_LENGTH
from posthog.hogql.transforms.trino.validate import TRINO_SUPPORTED_CALLS
from posthog.hogql.type_system import infer_cast_constant_type
from posthog.hogql.visitor import TraversingVisitor, clone_expr

from posthog.dataclasses import frozen
from posthog.exchange_rate_constants import EXCHANGE_RATE_DECIMAL_PRECISION

if TYPE_CHECKING:
    from posthog.hogql.database.models import Table

# Trino refuses a sorted LIMIT whose LIMIT + OFFSET is above this. On the outermost query a LIMIT that large
# cannot cut a result, so the printer drops it. In a nested query it can, so the printer refuses it.
TRINO_MAX_LIMIT = 2**31 - 1
TRINO_DECIMAL_MAX_PRECISION = 38
CLICKHOUSE_DECIMAL_MAX_SCALE = {32: 9, 64: 18, 128: 38, 256: 76}
CLICKHOUSE_DECIMAL_INT_BACKED_BITS = frozenset({32, 64})

_TRINO_SIMPLE_TYPES = {
    "bigint": "BIGINT",
    "bool": "BOOLEAN",
    "boolean": "BOOLEAN",
    "date": "DATE",
    "datetime": "TIMESTAMP",
    "double": "DOUBLE",
    "double precision": "DOUBLE",
    "float": "DOUBLE",
    "float32": "REAL",
    "float64": "DOUBLE",
    "int": "BIGINT",
    "int8": "TINYINT",
    "int16": "SMALLINT",
    "int32": "INTEGER",
    "int64": "BIGINT",
    "integer": "INTEGER",
    "json": "JSON",
    "real": "REAL",
    "smallint": "SMALLINT",
    "string": "VARCHAR",
    "text": "VARCHAR",
    "timestamp": "TIMESTAMP",
    "timestamp with local time zone": "TIMESTAMP WITH TIME ZONE",
    "timestamp with time zone": "TIMESTAMP WITH TIME ZONE",
    "timestamptz": "TIMESTAMP WITH TIME ZONE",
    "tinyint": "TINYINT",
    "uint8": "SMALLINT",
    "uint16": "INTEGER",
    "uint32": "BIGINT",
    "uint64": "DECIMAL(20, 0)",
    "uuid": "UUID",
    "varbinary": "VARBINARY",
    "varchar": "VARCHAR",
}
_TRINO_PARAMETERIZED_TYPE_RE = re.compile(
    r"^(decimal|numeric|varchar|char|fixedstring|datetime64|timestamp)\s*\((\d+(?:\s*,\s*\d+)?)\)$",
    re.IGNORECASE,
)
_TRINO_JOIN_TYPES = frozenset(
    {
        "JOIN",
        "INNER JOIN",
        "LEFT JOIN",
        "LEFT OUTER JOIN",
        "RIGHT JOIN",
        "RIGHT OUTER JOIN",
        "FULL JOIN",
        "FULL OUTER JOIN",
        "CROSS JOIN",
    }
)
_TRINO_SET_OPERATORS = frozenset(
    {
        "UNION DISTINCT",
        "UNION ALL",
        "INTERSECT DISTINCT",
        "INTERSECT ALL",
        "INTERSECT",
        "EXCEPT DISTINCT",
        "EXCEPT ALL",
        "EXCEPT",
    }
)
_TRINO_WINDOW_FUNCTIONS = frozenset(
    {
        "arbitrary",
        "array_agg",
        "avg",
        "count",
        "cume_dist",
        "dense_rank",
        "first_value",
        "lag",
        "last_value",
        "lead",
        "max",
        "max_by",
        "min",
        "min_by",
        "nth_value",
        "ntile",
        "percent_rank",
        "rank",
        "row_number",
        "sum",
        "stddev_pop",
    }
)
_TRINO_WINDOW_FUNCTION_RENAMES = {
    "any": "arbitrary",
    "anylast": "arbitrary",
    "argmax": "max_by",
    "argmin": "min_by",
    "grouparray": "array_agg",
    "stddevpop": "stddev_pop",
}
_TRINO_CONDITIONAL_WINDOW_FUNCTIONS = {
    "anyif": "arbitrary",
    "avgif": "avg",
    "countif": "count",
    "grouparrayif": "array_agg",
    "maxif": "max",
    "minif": "min",
    "sumif": "sum",
    "stddevpopif": "stddev_pop",
}
_TRINO_GROUP_ARRAY_FUNCTIONS = frozenset(
    {"array_agg", "grouparray", "grouparrayif", "groupuniqarray", "groupuniqarrayif"}
)
_TRINO_NO_FRAME_WINDOW_FUNCTIONS = frozenset({"lag", "lead"})
_TRINO_RANKING_WINDOW_FUNCTIONS = frozenset({"cume_dist", "dense_rank", "ntile", "percent_rank", "rank", "row_number"})
_TRINO_PEER_RANKING_WINDOW_FUNCTIONS = frozenset({"dense_rank", "rank"})
_TRINO_EXTRACT_FIELDS = frozenset(
    {
        "day",
        "day_of_week",
        "day_of_year",
        "dow",
        "doy",
        "hour",
        "minute",
        "month",
        "quarter",
        "second",
        "timezone_hour",
        "timezone_minute",
        "week",
        "year",
        "year_of_week",
        "yow",
    }
)
_TRINO_DATE_PARSE_SPECIFIERS = frozenset(
    {"%%", "%Y", "%y", "%m", "%c", "%d", "%e", "%H", "%k", "%h", "%I", "%l", "%i", "%s", "%S", "%f", "%p", "%T", "%r"}
)


_TRINO_REGEX_PATTERN_ARGUMENTS = {
    "countmatches": 1,
    "countmatchescaseinsensitive": 1,
    "extract": 1,
    "extractall": 1,
    "extractallgroups": 1,
    "extractallgroupshorizontal": 1,
    "extractallgroupsvertical": 1,
    "extractgroups": 1,
    "match": 1,
    "multimatchanyindex": 1,
    "regexpextract": 1,
    "replaceregexpall": 1,
    "replaceregexpone": 1,
    "splitbyregexp": 0,
}


# Printed as a Trino date, though the function registry declares no return type for them.
_DATE_FUNCTIONS = frozenset({"tomonday", "tolastdayofmonth", "tolastdayofweek"})
_BOOLEAN_PRINTED_FUNCTIONS = frozenset(
    {
        "bittest",
        "bittestall",
        "bittestany",
        "empty",
        "isvalidjson",
        "isvalidutf8",
        "jsonhas",
        "multisearchanycaseinsensitive",
        "notempty",
    }
)
_NEVER_NULL_BOOLEAN_FUNCTIONS = frozenset({"empty", "notempty"})
_BRANCH_PRESERVED_TYPES: tuple[type[ast.BooleanType] | type[ast.IntervalType], ...] = (
    ast.BooleanType,
    ast.IntervalType,
)
_ANY_HEAVY_CAPACITY = 10
_SCALAR_ARRAY_ITEM_TYPES = (
    ast.BooleanType,
    ast.DateTimeType,
    ast.DateType,
    ast.DecimalType,
    ast.FloatType,
    ast.IntegerType,
    ast.StringType,
)

_POSIX_CLASS_PATTERN = re.compile(r"\[:\^?[a-z]+:\]")
_TRANSFORM_SEARCH = "__hogql_transform_search"


def _is_literal(expr: ast.Expr) -> bool:
    if isinstance(expr, ast.Array):
        return all(isinstance(item, ast.Constant) for item in expr.exprs)
    return isinstance(expr, ast.Constant)


def _maps_to_literals(transform: ast.Call) -> bool:
    return len(transform.args) in {3, 4} and all(_is_literal(arg) for arg in transform.args[2:])


def _projection_name(column: ast.Expr) -> str | None:
    if isinstance(column, ast.Alias):
        return column.alias
    if isinstance(column, ast.Field) and isinstance(column.type, ast.FieldType):
        return column.type.name
    return None


def _without_hidden_aliases(expr: ast.Expr) -> ast.Expr:
    while isinstance(expr, ast.Alias) and expr.hidden:
        expr = expr.expr
    return expr


def _is_null_constant(expr: ast.Expr) -> bool:
    if isinstance(expr, ast.Alias):
        return _is_null_constant(expr.expr)
    return isinstance(expr, ast.Constant) and expr.value is None


def _splits_into_characters(function_name: str, separator: ast.Expr) -> bool:
    return function_name.lower() == "splitbystring" and isinstance(separator, ast.Constant) and separator.value == ""


def _escape_regex_pattern_argument(pattern: ast.Expr) -> ast.Expr:
    if isinstance(pattern, ast.Constant) and isinstance(pattern.value, str):
        escaped = _escape_regex_class_brackets(pattern.value)
        return pattern if escaped == pattern.value else ast.Constant(value=escaped, type=pattern.type)
    if isinstance(pattern, ast.Array):
        escaped_items = [_escape_regex_pattern_argument(item) for item in pattern.exprs]
        if all(escaped is item for escaped, item in zip(escaped_items, pattern.exprs)):
            return pattern
        return ast.Array(exprs=escaped_items, type=pattern.type)
    return pattern


def _escape_regex_class_brackets(pattern: str) -> str:
    """Keep RE2 bracket-expression meaning under Trino's Joni engine.

    RE2 reads `[` inside a class, and `]` as its first member, as literal characters.
    Joni reads the first as a nested class and the second as an empty class, so both get escaped.
    """
    result: list[str] = []
    index = 0
    in_class = False
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            if pattern.startswith("\\Q", index):
                quote_end = pattern.find("\\E", index + 2)
                end = len(pattern) if quote_end == -1 else quote_end + 2
                result.append(pattern[index:end])
                index = end
                continue
            result.append(pattern[index : index + 2])
            index += 2
            continue
        if not in_class:
            result.append(char)
            index += 1
            if char == "[":
                in_class = True
                if pattern.startswith("^", index):
                    result.append("^")
                    index += 1
                if pattern.startswith("]", index):
                    result.append("\\]")
                    index += 1
            continue
        posix_class = _POSIX_CLASS_PATTERN.match(pattern, index)
        if posix_class:
            result.append(posix_class.group())
            index = posix_class.end()
            continue
        if char == "[":
            result.append("\\[")
        else:
            result.append(char)
            in_class = char != "]"
        index += 1
    return "".join(result)


@frozen
class _BinaryArguments:
    left: str
    right: str


class _JoinByTypeFinder(TraversingVisitor):
    def __init__(self, table_type: ast.ColumnAliasedTableType) -> None:
        super().__init__()
        self.table_type = table_type
        self.found: ast.JoinExpr | None = None

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        if self.found is not None:
            return
        if node.type is self.table_type:
            self.found = node
            return
        super().visit_join_expr(node)


def _set_query_branch_types(set_type: ast.SelectSetQueryType) -> list[ast.SelectQueryType]:
    branches: list[ast.SelectQueryType] = []
    for branch in set_type.types:
        if isinstance(branch, ast.SelectSetQueryType):
            branches.extend(_set_query_branch_types(branch))
        else:
            branches.append(branch)
    return branches


class _SelectQueryIndex(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.by_type: dict[int, ast.SelectQuery] = {}
        self.aliased_expressions: dict[int, ast.Expr] = {}

    def visit(self, node: ast.AST | None) -> None:
        if isinstance(node, ast.Type):
            return
        super().visit(node)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        if node.type is not None:
            self.by_type[id(node.type)] = node
        super().visit_select_query(node)

    def visit_alias(self, node: ast.Alias) -> None:
        if node.type is not None:
            self.aliased_expressions[id(node.type)] = node.expr
        super().visit_alias(node)


_FIRST_ARGUMENT_TYPE_AGGREGATES = frozenset(
    {
        "any",
        "anyif",
        "anylast",
        "anylastif",
        "anyheavy",
        "argmax",
        "argmaxif",
        "argmin",
        "argminif",
        "max",
        "maxif",
        "min",
        "minif",
    }
)
_TRINO_SAMPLE_STATISTICS = frozenset(
    {"stddevsamp", "stddevsampif", "varsamp", "varsampif", "covarsamp", "covarsampif", "corr"}
)
_TRINO_FILTER_AWARE_AGGREGATES = frozenset(
    {"anyheavy", "anyheavyif", "avgweighted", "avgweightedif", "percentile_cont", "percentile_disc"}
    | _TRINO_SAMPLE_STATISTICS
    | TRINO_STATISTICAL_AGGREGATES
    | TRINO_INTERSECTION_AGGREGATES
    | TRINO_UNIQUE_ARRAY_AGGREGATES
    | TRINO_MOVING_ARRAY_AGGREGATES
    | TRINO_DELTA_AGGREGATES
    | TRINO_ARRAY_INSERT_AGGREGATES
    | TRINO_EXACT_QUANTILES
    | TRINO_EXACT_WEIGHTED_MEDIANS
    | TRINO_QUANTILES
    | _TRINO_GROUP_ARRAY_FUNCTIONS
)
_TRINO_NATIVE_FILTER_AGGREGATES = frozenset({"count", "sum", "avg", "min", "max", "countdistinct"})
_ARRAY_READ = "__hogql_array_read"
_ARRAY_INDEX = "__hogql_array_index"
_MAP_READ = "__hogql_map_read"
_PRINTED_IDENTIFIER = re.compile(r'"[^"]*"(?:\."[^"]*")*')
_INTERNAL_NAME_PREFIX = "__hogql_"
_PYTHON_DEFAULTS: dict[type[ast.ConstantType], object] = {
    ast.IntegerType: 0,
    ast.FloatType: 0,
    ast.DecimalType: 0,
    ast.StringType: "",
    ast.BooleanType: False,
}
_RESOLVER_UNSAFE_ITEM_TYPES = (ast.IntegerType, ast.FloatType, ast.DecimalType, ast.BooleanType)
_UNPROVEN_VALUE_TYPES = (ast.IntervalType, ast.DateType, ast.DateTimeType, ast.UnknownType)
_SELF_TYPED_VALUES = (ast.Constant, ast.TypeCast, ast.CompareOperation, ast.And, ast.Or, ast.Not)
_ARRAY_READ_DEFAULTS: tuple[tuple[type[ast.ConstantType], str], ...] = (
    (ast.IntegerType, "TINYINT '0'"),
    (ast.FloatType, "REAL '0'"),
    (ast.DecimalType, "DECIMAL '0'"),
    (ast.StringType, "''"),
    (ast.BooleanType, "FALSE"),
    (ast.DateType, "DATE '1970-01-01'"),
    (ast.ArrayType, "ARRAY[]"),
    (ast.MapType, "MAP()"),
)
_INTERVAL_PRESERVING_AGGREGATES = _FIRST_ARGUMENT_TYPE_AGGREGATES | {"sum", "sumif", "avg", "avgif"}
_ARITHMETIC_CALL_OPERATORS = {
    "plus": ast.ArithmeticOperationOp.Add,
    "minus": ast.ArithmeticOperationOp.Sub,
    "multiply": ast.ArithmeticOperationOp.Mult,
}


@frozen
class _ArithmeticOperands:
    op: ast.ArithmeticOperationOp
    left: ast.Expr
    right: ast.Expr


def _arithmetic_operands(node: ast.Expr) -> _ArithmeticOperands | None:
    if isinstance(node, ast.ArithmeticOperation):
        return _ArithmeticOperands(op=node.op, left=node.left, right=node.right)
    if isinstance(node, ast.Call) and len(node.args) == 2 and node.name.lower() in _ARITHMETIC_CALL_OPERATORS:
        return _ArithmeticOperands(
            op=_ARITHMETIC_CALL_OPERATORS[node.name.lower()], left=node.args[0], right=node.args[1]
        )
    return None


def _array_read_default(item_type: ast.ConstantType) -> str | None:
    if item_type.nullable or isinstance(item_type, (ast.StringJSONType, ast.StringArrayType)):
        return None
    for default_type, default in _ARRAY_READ_DEFAULTS:
        if isinstance(item_type, default_type):
            return default
    return None


def _type_shape(constant_type: ast.ConstantType) -> tuple[type, ...]:
    if isinstance(constant_type, ast.ArrayType):
        return (ast.ArrayType, *_type_shape(constant_type.item_type))
    return (type(constant_type),)


def _defaulted_map_read(printed_map: str, printed_key: str, default: str) -> str:
    missing = f"IF({printed_map} IS NULL OR {printed_key} IS NULL, NULL, {default})"
    present = f"contains(map_keys({printed_map}), {printed_key})"
    return f"IF({present}, element_at({printed_map}, {printed_key}), {missing})"


def _truncated_decimal_cast(value: str, source_type: ast.ConstantType | None, scale: int, trino_type: str) -> str:
    if isinstance(source_type, ast.FloatType):
        scaled = (
            f"IF(typeof({value}) = 'real', CAST({value} AS REAL) * REAL '1e{scale}', "
            f"CAST({value} AS DOUBLE) * DOUBLE '1e{scale}')"
        )
        return f"TRY_CAST(TRY_CAST(truncate({scaled}) AS BIGINT) * DECIMAL '{Decimal(1).scaleb(-scale):f}' AS {trino_type})"
    exact = f"TRY_CAST({value} AS DECIMAL({TRINO_DECIMAL_MAX_PRECISION}, {CLICKHOUSE_DECIMAL_MAX_SCALE[64]}))"
    return f"TRY_CAST(truncate({exact}, {scale}) AS {trino_type})"


def _bounds_checked_read(array: str, index: str, default: str, *, literal_index: bool) -> str:
    out_of_range = f"{index} > cardinality({array}) OR {index} < -cardinality({array})"
    if not literal_index:
        out_of_range = f"{index} = 0 OR {out_of_range}"
    return f"IF({array} IS NOT NULL AND ({out_of_range}), {default}, element_at({array}, {index}))"


DECIMAL_ROUNDING_FUNCTIONS = frozenset({"round", "roundbankers", "floor", "ceil", "trunc"})
LARGEST_SCALE_FUNCTIONS = frozenset({"plus", "minus", "least", "greatest"})
SCALE_KEEPING_ARITHMETIC_OPS = frozenset({ast.ArithmeticOperationOp.Add, ast.ArithmeticOperationOp.Sub})


def _branch_values(node: ast.Expr) -> list[ast.Expr] | None:
    if not isinstance(node, ast.Call):
        return None
    name = node.name.lower()
    if name == "if" and len(node.args) == 3:
        return node.args[1:]
    if name == "multiif" and len(node.args) % 2 == 1:
        return [*node.args[1:-1:2], node.args[-1]]
    if name in {"coalesce", "ifnull"}:
        return node.args
    return None


class TrinoPrinter(PostgresPrinter):
    DIALECT_NAME: ClassVar[HogQLDialect] = "trino"
    DIALECT_LABEL: ClassVar[str] = "Trino"

    def visit(self, node: ast.AST | None) -> str:
        hoisted = self.__dict__.get("_hoisted_aggregates")
        if hoisted and isinstance(node, ast.Call):
            reference = hoisted.get(expression_key(node))
            if reference is not None:
                return reference
        sql = super().visit(node)
        if len(sql) > MAX_TRINO_SQL_LENGTH:
            self._unsupported(
                "TRINO_SQL_SIZE_LIMIT",
                "The generated Trino SQL exceeds the compilation limit. Simplify the query.",
                node if isinstance(node, ast.Expr) else None,
            )
        return sql

    def _print_identifier(self, name: str) -> str:
        return escape_trino_identifier(name)

    def _get_function_renames(self) -> dict[str, str]:
        return TRINO_FUNCTION_RENAMES_LOWER

    def _get_function_handlers(self) -> dict[str, Callable[[list[str]], str]]:
        return TRINO_FUNCTION_HANDLERS_LOWER

    def _get_passthrough_functions(self) -> frozenset[str]:
        return TRINO_PASSTHROUGH_FUNCTIONS

    def _get_connection_supported_functions(self) -> set[str]:
        return set()

    def _render_group_by_all_clause(self) -> str:
        return "GROUP BY AUTO"

    def _assert_set_operator_supported(self, set_operator: str) -> None:
        if set_operator not in _TRINO_SET_OPERATORS:
            self._unsupported(
                "TRINO_SET_OPERATOR_UNSUPPORTED",
                f"Set operator '{set_operator}' is not supported in Trino mode.",
            )

    @staticmethod
    def _validate_row_count(value: ast.Expr, clause: str) -> int:
        count = constant_integer(value)
        if count is None or count < 0:
            raise TrinoLoweringError(
                "TRINO_ROW_COUNT_NON_LITERAL",
                clause,
                value,
                detail=f"{clause} must be a non-negative integer constant in Trino mode.",
            )
        return count

    def _append_select_limit_and_offset(
        self, clauses: list[str | None], node: ast.SelectQuery, limit: ast.Expr | None
    ) -> None:
        offset = self._validate_row_count(node.offset, "OFFSET") if node.offset is not None else 0
        if node.offset is not None:
            clauses.append(f"OFFSET {offset} ROWS")
        if limit is None:
            return
        count = self._validate_row_count(limit, "LIMIT")
        if node.order_by and not node.limit_percent and count + offset > TRINO_MAX_LIMIT:
            if node.offset is None and len(self.stack) > 1:
                # Trino drops the ORDER BY of a subquery unless OFFSET or LIMIT sits next to it, and it refuses a
                # sorted LIMIT above its cap. OFFSET 0 keeps the sort without cutting any row.
                clauses.append("OFFSET 0 ROWS")
            return
        if node.limit_percent:
            self._unsupported("TRINO_LIMIT_PERCENT_UNSUPPORTED", "LIMIT PERCENT is not supported in Trino mode.")
        if node.limit_with_ties:
            if not node.order_by:
                self._unsupported(
                    "TRINO_WITH_TIES_ORDER_REQUIRED",
                    "LIMIT WITH TIES requires ORDER BY in Trino mode.",
                    node,
                )
            clauses.append(f"FETCH FIRST {count} ROWS WITH TIES")
        else:
            clauses.append(f"LIMIT {count}")

    def _append_set_limit_and_offset(self, sql: str, node: ast.SelectSetQuery) -> str:
        suffixes: list[str] = []
        if node.offset is not None:
            suffixes.append(f"OFFSET {self._validate_row_count(node.offset, 'OFFSET')} ROWS")
        if node.limit is not None:
            count = self._validate_row_count(node.limit, "LIMIT")
            if node.limit_percent:
                self._unsupported("TRINO_LIMIT_PERCENT_UNSUPPORTED", "LIMIT PERCENT is not supported in Trino mode.")
            if node.limit_with_ties:
                self._unsupported(
                    "TRINO_SET_WITH_TIES_UNSUPPORTED",
                    "WITH TIES is not supported on Trino set queries.",
                    node,
                )
            suffixes.append(f"LIMIT {count}")
        if not suffixes:
            return sql
        separator = f"\n{self.indent(1)}" if self.pretty else " "
        return sql.rstrip() + separator + separator.join(suffixes)

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> str:
        node = self._align_set_query_types(node)
        values_sql = self._constant_rows_as_values(node)
        if values_sql is not None:
            return f"({values_sql})" if len(self.stack) > 1 else values_sql
        if not isinstance(node.initial_select_query, ast.SelectQuery) or not node.initial_select_query.ctes:
            return super().visit_select_set_query(node)
        ctes = node.initial_select_query.ctes

        # HogQL stores set-wide CTEs on the first operand. Trino's queryPrimary excludes WITH.
        query = clone_expr(node)
        assert isinstance(query.initial_select_query, ast.SelectQuery)
        query.initial_select_query.ctes = None
        recursive = any(cte.recursive for cte in ctes.values())
        if recursive:
            self._assert_recursive_cte_supported()
        prefix = ("WITH RECURSIVE " if recursive else "WITH ") + ", ".join(self.visit(cte) for cte in ctes.values())
        sql = f"{prefix} {super().visit_select_set_query(query)}"
        return f"({sql})" if len(self.stack) > 1 else sql

    def _visit_set_operand(self, node: ast.SelectQuery | ast.SelectSetQuery) -> str:
        if (
            isinstance(node, ast.SelectSetQuery)
            and isinstance(node.initial_select_query, ast.SelectQuery)
            and node.initial_select_query.ctes
        ):
            return f"(SELECT * FROM {self.visit(node)})"
        sql = super()._visit_set_operand(node)
        if isinstance(node, ast.SelectQuery) and node.ctes:
            return f"(SELECT * FROM {sql})"
        return sql

    def _unsupported(self, feature_code: str, detail: str, node: ast.Expr | None = None) -> NoReturn:
        construct = node.name if isinstance(node, ast.Call) else node.__class__.__name__ if node else detail
        raise TrinoLoweringError(feature_code, construct, node, detail=detail)

    def _invalid_function_arguments(self, node: ast.Call, detail: str) -> NoReturn:
        self._unsupported("TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED", detail, node)

    def _print_select_columns(self, columns: Iterable[ast.Expr]) -> list[str]:
        # A bare NULL output column has no Trino type, so CREATE TABLE AS rejects it.
        if len(self.stack) != 1:
            return super()._print_select_columns(columns)
        printed: list[str] = []
        for column in columns:
            if not _is_null_constant(column):
                printed.extend(super()._print_select_columns([column]))
            elif isinstance(column, ast.Alias) and not column.hidden:
                printed.append(f"CAST(NULL AS VARCHAR) AS {self._print_identifier(column.alias)}")
            else:
                printed.append("CAST(NULL AS VARCHAR)")
        return printed

    def _align_set_query_types(self, node: ast.SelectSetQuery) -> ast.SelectSetQuery:
        branches = self._set_query_branches(node)
        if not branches:
            return node
        is_top_level = len(self.stack) == 1
        width = min(len(branch.select) for branch in branches)
        targets: dict[int, str] = {}
        for index in range(width):
            expressions = [
                projection.expr if isinstance(projection := branch.select[index], ast.Alias) else projection
                for branch in branches
            ]
            types = [self._resolve_type(expression) for expression in expressions]
            if is_top_level and all(_is_null_constant(expression) for expression in expressions):
                targets[index] = "varchar"
            elif any(isinstance(value_type, ast.StringType) for value_type in types) and any(
                isinstance(
                    value_type,
                    (ast.IntegerType, ast.FloatType, ast.DecimalType, ast.BooleanType, ast.UUIDType),
                )
                for value_type in types
            ):
                targets[index] = "varchar"
            elif any(isinstance(value_type, ast.BooleanType) for value_type in types) and any(
                isinstance(value_type, (ast.IntegerType, ast.FloatType, ast.DecimalType)) for value_type in types
            ):
                targets[index] = "bigint"
        if not targets:
            return node
        lowered = clone_expr(node, clear_types=False)
        for branch in self._set_query_branches(lowered):
            for index, target in targets.items():
                projection = branch.select[index]
                expression = projection.expr if isinstance(projection, ast.Alias) else projection
                source_type = self._resolve_type(expression)
                cast_expression: ast.Expr = (
                    ast.Call(name="toJSONString", args=[expression])
                    if target == "varchar" and isinstance(source_type, (ast.ArrayType, ast.MapType, ast.TupleType))
                    else ast.TypeCast(expr=expression, type_name=target)
                )
                if isinstance(projection, ast.Alias):
                    projection.expr = cast_expression
                    projection.hidden = False
                else:
                    branch.select[index] = cast_expression
        return lowered

    def _constant_rows_as_values(self, node: ast.SelectSetQuery) -> str | None:
        """Print a UNION ALL of literal-only rows as one VALUES list.

        Trino gives every UNION ALL branch its own stage when the union feeds a repartitioning
        exchange (GROUP BY, DISTINCT, JOIN), so a hand-written list of a few hundred rows can
        exceed the query stage limit. VALUES is one plan node, with the same type coercion.
        """
        if node.limit is not None or node.offset is not None:
            return None
        if any(
            subsequent.set_operator != "UNION ALL" or not isinstance(subsequent.select_query, ast.SelectQuery)
            for subsequent in node.subsequent_select_queries
        ):
            return None
        queries = [
            node.initial_select_query,
            *(subsequent.select_query for subsequent in node.subsequent_select_queries),
        ]
        branches = [query for query in queries if isinstance(query, ast.SelectQuery)]
        if len(branches) != len(queries) or not all(self._is_constant_row(branch) for branch in branches):
            return None
        first = branches[0]
        if not all(isinstance(projection, ast.Alias) for projection in first.select):
            return None
        names = [projection.alias for projection in first.select if isinstance(projection, ast.Alias)]
        if len(set(names)) != len(names) or any(len(branch.select) != len(names) for branch in branches):
            return None
        rows = []
        for branch in branches:
            row = [
                self.visit(projection.expr if isinstance(projection, ast.Alias) else projection)
                for projection in branch.select
            ]
            rows.append(f"({', '.join(row)})")
        columns = ", ".join(self._print_identifier(name) for name in names)
        return f"SELECT * FROM (VALUES {', '.join(rows)}) AS {self._print_identifier('constant_rows')}({columns})"

    def _is_constant_row(self, node: ast.SelectQuery) -> bool:
        if (
            node.ctes
            or node.distinct
            or node.select_from is not None
            or node.array_join_list
            or node.window_exprs
            or node.where is not None
            or node.prewhere is not None
            or node.having is not None
            or node.qualify is not None
            or node.group_by
            or node.order_by
            or node.limit is not None
            or node.limit_by is not None
            or node.offset is not None
        ):
            return False
        expressions = [
            projection.expr if isinstance(projection, ast.Alias) else projection for projection in node.select
        ]
        # Trino expands a ROW value inside VALUES into separate columns, so a tuple column would change shape.
        if any(isinstance(expr, ast.Call) and expr.name.lower() == "tuple" for expr in expressions):
            return False
        return all(self._is_constant_expression(expr) for expr in expressions)

    def _is_constant_expression(self, node: ast.Expr) -> bool:
        if isinstance(node, ast.Constant):
            return True
        if isinstance(node, ast.TypeCast):
            return self._is_constant_expression(node.expr)
        if isinstance(node, ast.ArithmeticOperation):
            return self._is_constant_expression(node.left) and self._is_constant_expression(node.right)
        if isinstance(node, ast.Call):
            return (
                not node.params
                and not node.distinct
                and find_hogql_aggregation(node.name) is None
                # Window functions such as first_value print as Trino aggregates, which VALUES can't hold.
                and node.name.lower() not in _TRINO_WINDOW_FUNCTIONS
                and node.name.lower() not in _TRINO_WINDOW_FUNCTION_RENAMES
                and node.name.lower() not in _TRINO_CONDITIONAL_WINDOW_FUNCTIONS
                and all(self._is_constant_expression(arg) for arg in node.args)
            )
        return False

    def _set_query_branches(self, node: ast.SelectSetQuery) -> list[ast.SelectQuery]:
        branches: list[ast.SelectQuery] = []
        for branch in node.select_queries():
            if isinstance(branch, ast.SelectSetQuery):
                branches.extend(self._set_query_branches(branch))
            else:
                branches.append(branch)
        return branches

    def visit_constant(self, node: ast.Constant) -> str:
        if isinstance(node.value, str):
            return self._string_literal(node.value)
        if isinstance(node.value, float) and math.isfinite(node.value):
            return f"DOUBLE '{node.value!r}'"
        return super().visit_constant(node)

    def _string_literal(self, value: str) -> str:
        if "\0" in value:
            return self.context.add_value(value)
        return escape_trino_string(value)

    def visit_alias(self, node: ast.Alias) -> str:
        parent = self.stack[-2] if len(self.stack) > 1 else None
        if isinstance(parent, ast.SelectQuery) and any(expr is node for expr in parent.select):
            return super().visit_alias(node)
        return self.visit(node.expr)

    def visit_call(self, node: ast.Call) -> str:
        hoisted = self.__dict__.setdefault("_hoisted_aggregates", {})
        aggregates = aggregates_to_hoist(node, lambda call: expression_key(call) in hoisted)
        if aggregates:
            return self._visit_with_hoisted_aggregates(node, aggregates)
        name = node.name.lower()
        pattern_index = _TRINO_REGEX_PATTERN_ARGUMENTS.get(name)
        if pattern_index is not None and pattern_index < len(node.args):
            pattern = node.args[pattern_index]
            escaped_pattern = _escape_regex_pattern_argument(pattern)
            if escaped_pattern is not pattern:
                node = clone_expr(node, clear_types=False)
                node.args[pattern_index] = escaped_pattern
        if name in TRINO_WINDOW_ONLY_FUNCTIONS:
            self._invalid_function_arguments(node, f"{node.name} requires an OVER clause in Trino mode.")
        if name in TRINO_AGGREGATE_COMBINATORS:
            return self._visit_aggregate_combinator(node)
        if name in {"plus", "minus"} and len(node.args) == 2:
            offset = self._date_offset(node.args[0], node.args[1], subtract=name == "minus")
            if offset is not None:
                return self._print_date_offset(offset)
        filtered = self._visit_filtered_aggregate(node, name)
        if filtered is not None:
            return filtered
        if find_hogql_aggregation(node.name) is None and (
            node.distinct or node.within_group is not None or node.order_by is not None or node.filter_expr is not None
        ):
            self._unsupported(
                "TRINO_SCALAR_FUNCTION_MODIFIER_UNSUPPORTED",
                f"Scalar function '{node.name}' does not accept aggregate modifiers in Trino mode.",
                node,
            )
        comparison_operators = {
            "equals": ast.CompareOperationOp.Eq,
            "notequals": ast.CompareOperationOp.NotEq,
            "greater": ast.CompareOperationOp.Gt,
            "greaterorequals": ast.CompareOperationOp.GtEq,
            "less": ast.CompareOperationOp.Lt,
            "lessorequals": ast.CompareOperationOp.LtEq,
            "like": ast.CompareOperationOp.Like,
            "ilike": ast.CompareOperationOp.ILike,
            "notlike": ast.CompareOperationOp.NotLike,
            "notilike": ast.CompareOperationOp.NotILike,
        }
        if name in TRINO_TUPLE_OPERATORS:
            return self._visit_tuple_arithmetic(node)
        if name == "tupletonamevaluepairs":
            return self._visit_tuple_to_name_value_pairs(node)
        if name in TRINO_VECTOR_REWRITES:
            return self._visit_vector_rewrite(node)
        if name == "arrayreduce":
            return self._visit_array_reduce(node)
        if name == "arrayauc":
            return self._visit_array_auc(node)
        if name == "mappopulateseries":
            return self._visit_map_populate_series(node)
        if name in {
            "arraycumsum",
            "arraycumsumnonnegative",
            "arrayfill",
            "arrayreversefill",
            "arraysplit",
            "arrayreversesplit",
        }:
            return self._visit_array_scan(node)
        if name == "factorial" and (
            len(node.args) != 1
            or not (
                isinstance(self._resolve_type(node.args[0]), ast.IntegerType)
                or isinstance(node.args[0], ast.Constant)
                and node.args[0].value is None
            )
        ):
            self._invalid_function_arguments(node, "factorial requires an integer argument in Trino mode.")
        if name == "roundtoexp2":
            if len(node.args) != 1:
                self._invalid_function_arguments(node, "roundToExp2 requires one numeric argument in Trino mode.")
            value_type = self._resolve_type(node.args[0])
            if not isinstance(value_type, (ast.IntegerType, ast.FloatType)):
                self._invalid_function_arguments(
                    node, "roundToExp2 requires an integer or float argument in Trino mode."
                )
            target_type = "BIGINT" if isinstance(value_type, ast.IntegerType) else "DOUBLE"
            value = self.visit(node.args[0])
            if isinstance(value_type, ast.IntegerType):
                rounded = (
                    "reduce(sequence(0, 62), BIGINT '0', (__hogql_result, __hogql_exponent) -> "
                    "IF(__hogql_round_to_exp2 >= "
                    "bitwise_left_shift(BIGINT '1', CAST(__hogql_exponent AS INTEGER)), "
                    "bitwise_left_shift(BIGINT '1', CAST(__hogql_exponent AS INTEGER)), __hogql_result), "
                    "__hogql_result -> __hogql_result)"
                )
                return (
                    f"element_at(transform(ARRAY[CAST({value} AS {target_type})], __hogql_round_to_exp2 -> "
                    f"{rounded}), 1)"
                )
            rounded = "sign(__hogql_round_to_exp2) * power(2e0, floor(ln(abs(__hogql_round_to_exp2)) / ln(2e0)))"
            return (
                f"element_at(transform(ARRAY[CAST({value} AS {target_type})], __hogql_round_to_exp2 -> "
                f"IF(__hogql_round_to_exp2 = 0, CAST(0 AS {target_type}), CAST({rounded} AS {target_type}))), 1)"
            )
        if name in {"gcd", "lcm"}:
            if len(node.args) != 2 or any(
                not isinstance(self._resolve_type(argument), ast.IntegerType) for argument in node.args
            ):
                self._invalid_function_arguments(node, f"{node.name} requires two integer arguments in Trino mode.")
            left, right = (self.visit(argument) for argument in node.args)
            state_type = "ROW(first_value BIGINT, second_value BIGINT)"
            gcd = (
                f"reduce(sequence(1, 64), CAST(ROW(abs(__hogql_integer_pair[1]), "
                f"abs(__hogql_integer_pair[2])) AS {state_type}), "
                "(__hogql_state, __hogql_step) -> IF(__hogql_state[2] = 0, __hogql_state, "
                f"CAST(ROW(__hogql_state[2], mod(__hogql_state[1], __hogql_state[2])) AS {state_type})), "
                "__hogql_state -> __hogql_state[1])"
            )
            result = gcd
            if name == "lcm":
                result = f"abs(__hogql_integer_pair[1] / ({gcd}) * __hogql_integer_pair[2])"
            result = (
                "IF(__hogql_integer_pair[1] = 0 OR __hogql_integer_pair[2] = 0, "
                f"fail('{node.name} does not accept zero'), {result})"
            )
            return (
                f"element_at(transform(ARRAY[CAST(ROW({left}, {right}) AS {state_type})], "
                f"__hogql_integer_pair -> {result}), 1)"
            )
        if name in comparison_operators:
            if len(node.args) != 2:
                self._invalid_function_arguments(node, f"{node.name} expects exactly 2 arguments in Trino mode.")
            return self.visit_compare_operation(
                ast.CompareOperation(op=comparison_operators[name], left=node.args[0], right=node.args[1])
            )
        if name in {"if", "multiif"}:
            if len(node.args) < 3 or len(node.args) % 2 == 0 or (name == "if" and len(node.args) != 3):
                self._invalid_function_arguments(node, f"{node.name} expects condition/value pairs and a default.")
            values_as_integers = self._mixes_boolean_and_numeric(_branch_values(node) or [])
            cases = [
                f"WHEN {self._visit_predicate(node.args[index])} "
                f"THEN {self._visit_branch_value(node.args[index + 1], values_as_integers)}"
                for index in range(0, len(node.args) - 1, 2)
            ]
            return f"CASE {' '.join(cases)} ELSE {self._visit_branch_value(node.args[-1], values_as_integers)} END"
        if (
            name
            in {
                "countif",
                "countdistinctif",
                "uniqif",
                "uniqexactif",
                "sumif",
                "avgif",
                "minif",
                "maxif",
                "anyif",
                "anylastif",
            }
            and node.args
        ):
            if self._is_numeric(node.args[-1]) or self._is_dynamic_property(node.args[-1]):
                lowered = clone_expr(node, clear_types=False)
                lowered.args[-1] = ast.TypeCast(expr=lowered.args[-1], type_name="boolean")
                return self.visit_call(lowered)
        if (
            name in {"coalesce", "ifnull", "nullif"}
            and any(isinstance(self._resolve_type(arg), ast.BooleanType) for arg in node.args)
            and any(self._is_dynamic_property(arg) for arg in node.args)
        ):
            lowered = clone_expr(node, clear_types=False)
            lowered.args = [
                ast.TypeCast(expr=arg, type_name="boolean") if self._is_dynamic_property(arg) else arg
                for arg in lowered.args
            ]
            return self.visit_call(lowered)
        if name in {"coalesce", "ifnull", "nullif"} and self._mixes_boolean_and_numeric(node.args):
            coerced_args = [self._visit_branch_value(arg, as_integer=True) for arg in node.args]
            function = "nullif" if name == "nullif" else "coalesce"
            return f"{function}({', '.join(coerced_args)})"
        if (
            name in {"coalesce", "ifnull", "nullif"}
            and any(isinstance(self._resolve_type(arg), ast.StringType) for arg in node.args)
            and any(self._is_numeric(arg) for arg in node.args)
        ):
            coerced_args = [
                self.visit(arg)
                if isinstance(self._resolve_type(arg), ast.StringType)
                else f"CAST({self.visit(arg)} AS VARCHAR)"
                for arg in node.args
            ]
            function = "nullif" if name == "nullif" else "coalesce"
            return f"{function}({', '.join(coerced_args)})"
        if (
            name == "tostring"
            and len(node.args) == 1
            and isinstance(self._resolve_type(node.args[0]), (ast.ArrayType, ast.MapType, ast.TupleType))
        ):
            return f"json_format(CAST({self.visit(node.args[0])} AS JSON))"
        if name in {"empty", "notempty"}:
            return self._visit_empty(node, negated=name == "notempty")
        if name in {"in", "notin"}:
            if len(node.args) != 2:
                self._invalid_function_arguments(node, f"{node.name} expects exactly 2 arguments in Trino mode.")
            return self._visit_membership(node.args[0], node.args[1], negated=name == "notin")
        if name == "arraymax":
            return f"array_max({self._visit_mapped_array_arg(node)})"
        if name == "arrayenumerate":
            value = self._visit_unary_arg(node)
            return f"IF(cardinality({value}) = 0, CAST(ARRAY[] AS ARRAY(BIGINT)), {array_indexes(value)})"
        if name in {"arrayexists", "arrayall"}:
            return self._visit_lambda_array_call(node, "any_match" if name == "arrayexists" else "all_match")
        if name == "intdiv":
            binary_args = self._visit_binary_args(node)
            if not all(self._is_integer_operand(arg) for arg in node.args):
                self._unsupported(
                    "TRINO_INT_DIV_TYPE_UNSUPPORTED", "intDiv requires integer operands in Trino mode.", node
                )
            return f"(CAST({binary_args.left} AS BIGINT) / CAST({binary_args.right} AS BIGINT))"
        if name in {"accuratecast", "accuratecastornull"}:
            return self._visit_accurate_cast(node, nullable=name == "accuratecastornull")
        if name == "format":
            return self._visit_format(node)
        if name == "toipv4" and len(node.args) == 1 and isinstance(self._resolve_type(node.args[0]), ast.IntegerType):
            value = self.visit(node.args[0])
            address = (
                "CAST(array_join(transform(ARRAY[24, 16, 8, 0], __hogql_shift -> "
                "CAST(bitwise_and(bitwise_right_shift_arithmetic(__hogql_ipv4, __hogql_shift), 255) AS VARCHAR)), '.') "
                "AS IPADDRESS)"
            )
            result = f"IF(__hogql_ipv4 BETWEEN 0 AND 4294967295, {address}, fail('IPv4 number is out of range'))"
            return (
                f"element_at(transform(ARRAY[CAST({value} AS BIGINT)], __hogql_ipv4 -> "
                f"IF(__hogql_ipv4 IS NULL, NULL, {result})), 1)"
            )
        if name in {"_toint8", "_toint16", "_toint32", "_toint64"}:
            return self._visit_internal_integer_cast(node)
        if name == "multiplydecimal":
            return self._visit_multiply_decimal(node)
        if name == "dividedecimal" and len(node.args) == 3:
            return self._visit_divide_decimal_with_scale(node)
        if name == "roundbankers":
            return self._visit_round_bankers(node)
        if name == "extracturlparameter":
            binary_args = self._visit_binary_args(node)
            without_fragment = f"split_part({binary_args.left}, '#', 1)"
            query = f"IF(strpos({without_fragment}, '?') > 0, substr({without_fragment}, strpos({without_fragment}, '?') + 1), '')"
            parameter = f"element_at(filter(split({query}, '&'), __hogql_parameter -> split_part(__hogql_parameter, '=', 1) = {binary_args.right}), 1)"
            return f"coalesce(substr({parameter}, length({binary_args.right}) + 2), '')"
        if name == "arrayzip":
            if not 2 <= len(node.args) <= 5:
                self._unsupported(
                    "TRINO_ARRAY_ZIP_DYNAMIC_UNSUPPORTED",
                    "arrayZip requires two to five arrays in Trino mode.",
                    node,
                )
            if (
                all(isinstance(arg, ast.Array) for arg in node.args)
                and len({len(arg.exprs) for arg in node.args if isinstance(arg, ast.Array)}) != 1
            ):
                self._invalid_function_arguments(node, "arrayZip requires equal-length arrays.")
            arrays = [self.visit(arg) for arg in node.args]
            zipped = f"zip({', '.join(arrays)})"
            if all(isinstance(arg, ast.Array) for arg in node.args):
                return zipped
            same_length = " AND ".join(f"cardinality({arrays[0]}) = cardinality({array})" for array in arrays[1:])
            return f"IF({same_length}, {zipped}, fail('arrayZip requires equal-length arrays'))"
        if name in {
            "extractallgroups",
            "extractallgroupshorizontal",
            "extractallgroupsvertical",
            "extractgroups",
            "regexpextract",
            "replaceregexpone",
        }:
            return self._visit_constant_regex(node)
        if name == "median":
            if node.distinct or node.order_by or node.filter_expr or node.params:
                self._unsupported(
                    "TRINO_MEDIAN_MODIFIER_UNSUPPORTED", "median modifiers are not supported in Trino mode.", node
                )
            return f"approx_percentile({self._visit_unary_arg(node)}, 0.5)"
        if name == "medianif":
            if node.distinct or node.order_by or node.filter_expr or node.params or len(node.args) != 2:
                self._unsupported(
                    "TRINO_MEDIAN_MODIFIER_UNSUPPORTED",
                    "medianIf requires exactly one value and one condition in Trino mode.",
                    node,
                )
            return f"approx_percentile({self.visit(node.args[0])}, 0.5) FILTER (WHERE {self._visit_predicate(node.args[1])})"
        if name == "topk":
            return self._visit_top_k(node)
        if name in {"anyheavy", "anyheavyif"}:
            return self._visit_any_heavy(node)
        if name == "multimatchanyindex":
            return self._visit_multi_match_any_index(node)
        if name == "transform" and _maps_to_literals(node):
            return self._visit_literal_transform(node)
        if name in {"avgweighted", "avgweightedif"}:
            return self._visit_weighted_average(node)
        if name == "tonullablestring":
            return self._visit_to_nullable_string(node)
        if name == "to_timestamp":
            return self._visit_to_timestamp(node)
        if name == "defaultvalueoftypename":
            return self._visit_default_value_of_type_name(node)
        if name == "datename":
            return self._visit_date_name(node)
        if name in TRINO_STATISTICAL_AGGREGATES:
            return self._visit_statistical_aggregate(node)
        if name in TRINO_INTERSECTION_AGGREGATES:
            return self._visit_max_intersections(node)
        if name in TRINO_UNIQUE_ARRAY_AGGREGATES:
            return self._visit_unique_array_aggregate(node)
        if name in TRINO_MOVING_ARRAY_AGGREGATES:
            return self._visit_moving_array_aggregate(node)
        if name in TRINO_DELTA_AGGREGATES:
            return self._visit_delta_sum(node)
        if name in TRINO_ARRAY_INSERT_AGGREGATES:
            return self._visit_group_array_insert_at(node)
        if name in TRINO_EXACT_QUANTILES:
            return self._visit_exact_quantile(node, filtered=name.endswith("if"))
        if name in TRINO_EXACT_WEIGHTED_MEDIANS:
            return self._visit_exact_weighted_median(node)
        if name in TRINO_QUANTILES:
            return self._visit_quantiles(node)
        if name in {
            "ngramdistance",
            "ngramdistancecaseinsensitive",
            "ngramdistanceutf8",
            "ngramsearch",
            "ngramsearchcaseinsensitive",
            "ngramsearchutf8",
        }:
            return self._visit_ngram(
                node,
                utf8=name.endswith("utf8"),
                case_insensitive="caseinsensitive" in name,
                search=name.startswith("ngramsearch"),
            )
        if name == "formatreadabletimedelta":
            return self._visit_format_readable_time_delta(node)
        if name == "convertcurrency":
            return self._visit_convert_currency(node)
        if name == "aggregate_funnel_trends":
            self._unsupported(
                "TRINO_FUNCTION_UNSUPPORTED",
                "aggregate_funnel_trends has no verified Trino implementation. Run this query on ClickHouse.",
                node,
            )
        if name == "cityhash64":
            return self._visit_city_hash_64(node)
        if name == "totypename":
            self._unsupported(
                "TRINO_FUNCTION_UNSUPPORTED",
                "toTypeName depends on ClickHouse physical types and has no semantics-preserving Trino implementation.",
                node,
            )
        if name == "bitnot":
            self._unsupported(
                "TRINO_FUNCTION_UNSUPPORTED",
                "bitNot depends on the signed width of its ClickHouse argument.",
                node,
            )
        if name == "domain":
            value = self._visit_unary_arg(node)
            return f"IF({value} IS NULL, NULL, coalesce(TRY(url_extract_host(CAST({value} AS VARCHAR))), ''))"
        if name == "hex":
            value = self._visit_unary_arg(node)
            return f"to_hex(to_utf8(CAST({value} AS VARCHAR)))"
        if name == "touuidordefault":
            binary_args = self._visit_binary_args(node)
            return f"coalesce(TRY_CAST({binary_args.left} AS UUID), TRY_CAST({binary_args.right} AS UUID))"
        if name == "reinterpretasuuid":
            value = self._visit_unary_arg(node)
            value_type = self._resolve_type(node.args[0])
            if not isinstance(value_type, ast.IntegerType):
                self._invalid_function_arguments(node, "reinterpretAsUUID requires an integer argument in Trino mode.")
            hexadecimal = f"format('%016x0000000000000000', CAST({value} AS BIGINT))"
            formatted = (
                f"concat(substr({hexadecimal}, 1, 8), '-', substr({hexadecimal}, 9, 4), '-', "
                f"substr({hexadecimal}, 13, 4), '-', substr({hexadecimal}, 17, 4), '-', "
                f"substr({hexadecimal}, 21, 12))"
            )
            return f"CAST({formatted} AS UUID)"
        if name == "cuttofirstsignificantsubdomain":
            value = self._visit_unary_arg(node)
            labels = f"filter(split(lower(trim(TRAILING '.' FROM {value})), '.'), __hogql_label -> __hogql_label <> '')"
            return f"IF(cardinality({labels}) < 2, '', array_join(slice({labels}, cardinality({labels}) - 1, 2), '.'))"
        if name in _TRINO_SAMPLE_STATISTICS:
            return self._visit_sample_statistic(node)
        if name in {"percentile_cont", "percentile_disc"}:
            return self._visit_percentile_within_group(node, continuous=name == "percentile_cont")
        if name in {"tostartofyear", "tostartofquarter"}:
            unit = "year" if name == "tostartofyear" else "quarter"
            return f"CAST(date_trunc('{unit}', {self._visit_unary_arg(node)}) AS DATE)"
        if len(node.args) == 2 and (
            name in {"floor", "ceil"}
            or (name == "trunc" and isinstance(self._resolve_type(node.args[0]), ast.FloatType))
        ):
            binary_args = self._visit_binary_args(node)
            scale = f"power(10, {binary_args.right})"
            rounding = "truncate" if name == "trunc" else name
            return f"({rounding}({binary_args.left} * {scale}) / {scale})"
        if name == "tostartofinterval":
            return self._visit_start_of_interval(node)
        if name == "date_bin":
            return self._visit_date_bin(node)
        if name == "mapfromarrays":
            return self._visit_map_from_arrays(node)
        if name in {"datediff", "date_diff"} and len(node.args) == 3:
            unit_expr = node.args[0]
            if isinstance(unit_expr, ast.Constant) and isinstance(unit_expr.value, str):
                unit_expr = ast.Constant(value=unit_expr.value.lower().removesuffix("s"))
            rendered_args = [self.visit(unit_expr)]
            for arg in node.args[1:]:
                value = self.visit(arg)
                rendered_args.append(
                    f"CAST({value} AS TIMESTAMP)" if isinstance(self._resolve_type(arg), ast.StringType) else value
                )
            return f"date_diff({', '.join(rendered_args)})"
        if name == "length" and node.args and isinstance(self._resolve_type(node.args[0]), ast.ArrayType):
            return self._visit_unary_function(node, "cardinality")
        if (name in {"sum", "avg"} and len(node.args) == 1) or (name in {"sumif", "avgif"} and len(node.args) == 2):
            numeric_value = self._numeric_aggregate_value(node.args[0])
            if numeric_value is not None:
                lowered = clone_expr(node, clear_types=False)
                lowered.args[0] = numeric_value
                return self.visit_call(lowered)
        if name in {"toint", "tointorzero", "tointordefault", "_touint64"} and node.args:
            arg = node.args[0]
            arg_type = self._resolve_type(arg)
            if isinstance(arg_type, ast.DateType):
                return f"date_diff('day', DATE '1970-01-01', {self.visit(arg)})"
            if isinstance(arg_type, ast.DateTimeType):
                return f"CAST(to_unixtime({self.visit(arg)}) AS BIGINT)"
            if isinstance(arg_type, ast.BooleanType):
                # A CASE would turn NULL into 0; the cast keeps it NULL like ClickHouse.
                return f"CAST({self.visit(arg)} AS BIGINT)"
            if name == "toint" and isinstance(arg_type, ast.StringType):
                return f"TRY_CAST({self.visit(arg)} AS BIGINT)"
            # HogQL toInt is accurateCastOrNull, which maps a fractional, NaN or out-of-range float to NULL
            # but truncates a decimal. A Trino CAST rounds and raises instead.
            if name == "toint" and isinstance(arg_type, ast.FloatType):
                return self._visit_accurate_cast(
                    ast.Call(name="accurateCastOrNull", args=[arg, ast.Constant(value="Int64")]), nullable=True
                )
            if name == "toint" and isinstance(arg_type, ast.DecimalType):
                return f"TRY_CAST(truncate({self.visit(arg)}) AS BIGINT)"
        if name in {"tofloat", "tofloatorzero", "tofloatordefault"} and node.args:
            arg = node.args[0]
            arg_type = self._resolve_type(arg)
            if isinstance(arg_type, ast.DateType):
                return f"CAST(date_diff('day', DATE '1970-01-01', {self.visit(arg)}) AS DOUBLE)"
            if isinstance(arg_type, ast.DateTimeType):
                return f"to_unixtime({self.visit(arg)})"
            # HogQL defines toFloat as accurateCastOrNull, so unparsable input becomes NULL instead of an error.
            if name == "tofloat" and len(node.args) == 1 and isinstance(arg_type, (ast.StringType, ast.UnknownType)):
                return f"TRY_CAST({self.visit(arg)} AS DOUBLE)"
        if (
            name == "todate"
            and len(node.args) == 1
            and isinstance(self._resolve_type(node.args[0]), ast.StringType)
            and not (
                isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", node.args[0].value)
            )
        ):
            # HogQL defines toDate on a string as toDateOrNull, which also accepts a full timestamp.
            value = self.visit(node.args[0])
            return (
                f"coalesce(TRY(date({value})), TRY(date(CAST({value} AS TIMESTAMP(12)))), "
                f"TRY(date(from_iso8601_timestamp({value}))))"
            )
        if (
            re.fullmatch(r"(?:add|subtract)(?:Seconds|Minutes|Hours|Days|Weeks|Months|Quarters|Years)", node.name)
            and node.args
            and isinstance(self._resolve_type(node.args[0]), ast.StringType)
        ):
            subtract = node.name.startswith("subtract")
            unit_name = node.name[8 if subtract else 3 : -1].lower()
            amount = self.visit(node.args[1])
            if subtract:
                amount = f"-({amount})"
            return f"date_add('{unit_name}', {amount}, CAST({self.visit(node.args[0])} AS TIMESTAMP))"
        if name == "tounixtimestamp" and node.args and self._is_numeric(node.args[0]):
            return f"CAST({self.visit(node.args[0])} AS BIGINT)"
        if name == "todatetime" and node.args:
            value_expr = node.args[0]
            if (
                isinstance(value_expr, ast.Constant)
                and isinstance(value_expr.value, str)
                and re.search(r"T.*(?:Z|[+-]\d\d:\d\d)$", value_expr.value)
            ):
                timestamp = f"from_iso8601_timestamp({self.visit(value_expr)})"
                if len(node.args) == 1:
                    return f"CAST({timestamp} AS TIMESTAMP)"
                if len(node.args) == 2:
                    return f"at_timezone({timestamp}, {self.visit(node.args[1])})"
                self._invalid_function_arguments(
                    node, "toDateTime expects a value and optional timezone in Trino mode."
                )
            if self._is_numeric(value_expr) or (
                isinstance(value_expr, ast.Call)
                and value_expr.name.lower() == "tostring"
                and value_expr.args
                and self._is_numeric(value_expr.args[0])
            ):
                return self._print_unix_timestamp(value_expr, node.args[1] if len(node.args) == 2 else None)
            if isinstance(self._resolve_type(value_expr), ast.StringType) and not isinstance(value_expr, ast.Constant):
                value = self.visit(value_expr)
                timestamp = f"coalesce(TRY_CAST({value} AS TIMESTAMP), CAST(TRY(from_iso8601_timestamp({value})) AS TIMESTAMP), CAST(from_unixtime(TRY_CAST({value} AS DOUBLE)) AS TIMESTAMP))"
                return f"with_timezone({timestamp}, {self.visit(node.args[1])})" if len(node.args) == 2 else timestamp
            if len(node.args) == 2:
                return f"with_timezone(CAST({self.visit(value_expr)} AS TIMESTAMP), {self.visit(node.args[1])})"
        if name == "totimezone":
            binary_args = self._visit_binary_args(node)
            return f"at_timezone(with_timezone(CAST({binary_args.left} AS TIMESTAMP), 'UTC'), {binary_args.right})"
        if name == "parsedatetime":
            return self._visit_parse_datetime(node)
        if name == "parsedatetimebesteffort":
            return self._visit_parse_datetime_best_effort(node)
        if name == "tolastdayofweek":
            return self._visit_to_last_day_of_week(node)
        if name == "todatetime64":
            return self._visit_to_datetime64(node)
        if name == "concat":
            if node.distinct or node.order_by:
                self._unsupported(
                    "TRINO_CONCAT_MODIFIER_UNSUPPORTED",
                    "concat does not support DISTINCT or ORDER BY in Trino mode.",
                    node,
                )
            rendered_args = [f"CAST({self.visit(arg)} AS VARCHAR)" for arg in node.args]
            return f"concat({', '.join(rendered_args)})"
        if name == "repeat":
            binary_args = self._visit_binary_args(node)
            return (
                f"CASE WHEN {binary_args.left} IS NULL OR {binary_args.right} IS NULL THEN NULL "
                f"ELSE array_join(repeat({binary_args.left}, {binary_args.right}), '') END"
            )
        if name in {
            "jsonextract",
            "jsonextractstring",
            "jsonextractraw",
            "jsonextractarrayraw",
            "jsonextractint",
            "jsonextractuint",
            "jsonextractfloat",
            "jsonextractbool",
        }:
            return self._visit_json_extract(node)
        if name in {"jsonextractkeys", "jsonextractkeysandvaluesraw", "jsonhas", "jsonlength"}:
            return self._visit_json_metadata(node)
        if name == "jsonextractkeysandvalues":
            return self._visit_json_extract_keys_and_values(node)
        if name == "jsontype":
            return self._visit_json_type(node)
        if name == "tojsonstring":
            return self._visit_to_json_string(node)
        if name == "arraymap":
            return self._visit_lambda_array_call(node, "transform")
        if name == "arrayfilter":
            return self._visit_lambda_array_call(node, "filter")
        if name == "arrayfold":
            if len(node.args) != 3 or not isinstance(node.args[0], ast.Lambda) or len(node.args[0].args) != 2:
                self._invalid_function_arguments(
                    node, "arrayFold expects a two-argument lambda, array, and initial state."
                )
            state = self._print_identifier("__hogql_array_fold_state")
            return (
                f"reduce({self.visit(node.args[1])}, {self.visit(node.args[2])}, {self.visit(node.args[0])}, "
                f"{state} -> {state})"
            )
        if name == "arraycount":
            return f"cardinality({self._visit_lambda_array_call(node, 'filter')})"
        if name == "countequal":
            binary_args = self._visit_binary_args(node)
            return (
                f"element_at(transform(ARRAY[ROW({binary_args.left}, {binary_args.right})], __hogql_args -> "
                "cardinality(filter(__hogql_args[1], __hogql_item -> "
                "__hogql_item IS NOT DISTINCT FROM __hogql_args[2]))), 1)"
            )
        if name == "multisearchanycaseinsensitive":
            binary_args = self._visit_binary_args(node)
            return f"any_match({binary_args.right}, __hogql_needle -> strpos(lower({binary_args.left}), lower(__hogql_needle)) > 0)"
        if name == "arrayelement":
            return self._visit_array_element_call(node)
        if name == "arraydistinct":
            return self._visit_unary_function(node, "array_distinct")
        if name == "extractall":
            binary_args = self._visit_binary_args(node)
            pattern = node.args[1]
            if isinstance(pattern, ast.Constant) and isinstance(pattern.value, str):
                group = self._first_regex_capture_group(pattern.value)
                return f"regexp_extract_all({binary_args.left}, {binary_args.right}, {group})"
            return (
                f"coalesce(TRY(regexp_extract_all({binary_args.left}, {binary_args.right}, 1)), "
                f"regexp_extract_all({binary_args.left}, {binary_args.right}, 0))"
            )
        if name == "arraysort":
            if len(node.args) == 2 and isinstance(node.args[0], ast.Lambda):
                return self._visit_array_sort_key(node)
            return self._visit_unary_function(node, "array_sort")
        if name == "arrayreversesort":
            if len(node.args) == 2 and isinstance(node.args[0], ast.Lambda):
                return f"reverse({self._visit_array_sort_key(node)})"
            return f"reverse({self._visit_unary_function(node, 'array_sort')})"
        if name == "arrayflatten":
            return self._visit_unary_function(node, "flatten")
        if name == "arraymin":
            return f"array_min({self._visit_mapped_array_arg(node)})"
        if name in {"arrayfirst", "arraylast"}:
            return self._visit_array_first(node)
        if name == "arraylastindex":
            return self._visit_array_last_index(node)
        if name == "arrayresize" and len(node.args) == 2:
            array_type = self._resolve_type(node.args[0])
            if not isinstance(array_type, ast.ArrayType):
                self._invalid_function_arguments(node, "arrayResize requires a resolved array item type in Trino mode.")
            args = [self.visit(arg) for arg in node.args]
            default = self._default_value(array_type.item_type, node)
            if default == "NULL":
                default = f"element_at({args[0]}, cardinality({args[0]}) + 1)"
            args.append(default)
            return TRINO_FUNCTION_HANDLERS_LOWER[name](args)
        if name == "arrayconcat":
            return self._visit_variadic_function(node, "concat", minimum=2)
        if name == "arraysum":
            value = self._visit_mapped_array_arg(node)
            return f"reduce({value}, CAST(0 AS DOUBLE), (s, x) -> s + coalesce(CAST(x AS DOUBLE), 0), s -> s)"
        if name == "has":
            return self._visit_binary_function(node, "contains")
        if name == "hasany":
            binary_args = self._visit_binary_args(node)
            return f"(cardinality(array_intersect({binary_args.left}, {binary_args.right})) > 0)"
        if name == "hasall":
            binary_args = self._visit_binary_args(node)
            return f"(cardinality(array_except({binary_args.right}, {binary_args.left})) = 0)"
        if name == "range":
            return self._visit_range(node)
        if name in {"argmax", "argmin"}:
            return self._visit_binary_function(node, "max_by" if name == "argmax" else "min_by")
        if name in {"argmaxif", "argminif"}:
            if len(node.args) != 3:
                self._invalid_function_arguments(node, f"{node.name} expects exactly 3 arguments in Trino mode.")
            rendered_args = [self.visit(arg) for arg in node.args[:2]]
            target = "max_by" if name == "argmaxif" else "min_by"
            return (
                f"{target}({rendered_args[0]}, {rendered_args[1]}) FILTER (WHERE {self._visit_predicate(node.args[2])})"
            )
        if name in _TRINO_GROUP_ARRAY_FUNCTIONS:
            return self._visit_group_array(node)
        if name == "countdistinct":
            return self._visit_count_distinct(node)
        if name == "first_value":
            if len(node.args) != 1:
                self._invalid_function_arguments(node, "first_value expects exactly 1 argument in Trino mode.")
            return f"arbitrary({self.visit(node.args[0])})"
        if name == "todecimal":
            return self._visit_to_decimal(node)
        if name == "tuple":
            return f"ROW({', '.join(self.visit(arg) for arg in node.args)})"
        if name == "tupleelement":
            return self._visit_tuple_element(node)
        if name == "match":
            return self._visit_binary_function(node, "regexp_like")
        if name in {"splitbychar", "splitbystring"}:
            if len(node.args) == 3:
                split = self._visit_split(node)
                maximum = self.visit(node.args[2])
                return f"CASE WHEN {maximum} = 0 THEN {split} ELSE slice({split}, 1, {maximum}) END"
            if len(node.args) != 2:
                self._invalid_function_arguments(node, f"{node.name} expects exactly 2 arguments in Trino mode.")
            return self._visit_split(node)
        if name == "md5":
            rendered_value = self._visit_unary_arg(node)
            return f"to_hex(md5(to_utf8(CAST({rendered_value} AS VARCHAR))))"
        if name == "sha1":
            rendered_value = self._visit_unary_arg(node)
            # Trino's to_hex is uppercase; HogQL sha1 returns lowercase across dialects.
            return f"lower(to_hex(sha1(to_utf8(CAST({rendered_value} AS VARCHAR)))))"
        if name == "extract":
            return self._visit_extract(node)
        if name in {"quantile", "quantileif"}:
            return self._visit_quantile(node, filtered=name == "quantileif")
        if name in {"dateadd", "datesub"}:
            if len(node.args) == 2:
                binary_args = self._visit_binary_args(node)
                return f"({binary_args.left} {'+' if name == 'dateadd' else '-'} {binary_args.right})"
            if len(node.args) == 3:
                unit, amount, value = (self.visit(arg) for arg in node.args)
                if name == "datesub":
                    amount = f"-({amount})"
                return f"date_add({unit}, {amount}, {value})"
            self._invalid_function_arguments(node, f"{node.name} expects two or three arguments in Trino mode.")
        if name in {"datetrunc", "date_trunc"} and len(node.args) == 3:
            unit, value, timezone = (self.visit(arg) for arg in node.args)
            zoned_value = f"at_timezone(with_timezone(CAST({value} AS TIMESTAMP), 'UTC'), {timezone})"
            truncated = f"date_trunc({unit}, {zoned_value})"
            if isinstance(node.args[0], ast.Constant) and str(node.args[0].value).lower() in {
                "year",
                "quarter",
                "month",
                "week",
            }:
                return f"CAST({truncated} AS DATE)"
            return truncated
        if name in {"datetrunc", "date_trunc"} and len(node.args) == 2:
            unit, value = (self.visit(arg) for arg in node.args)
            truncated = f"date_trunc({unit}, {value})"
            if isinstance(node.args[0], ast.Constant) and str(node.args[0].value).lower() in {
                "year",
                "quarter",
                "month",
                "week",
            }:
                return f"CAST({truncated} AS DATE)"
            return truncated
        if name == "tostartofday" and len(node.args) == 2:
            value, timezone = (self.visit(arg) for arg in node.args)
            zoned_value = f"at_timezone(with_timezone(CAST({value} AS TIMESTAMP), 'UTC'), {timezone})"
            return f"date_trunc('day', {zoned_value})"
        if name == "date_part":
            return self._visit_date_part(node)
        if name == "json_value":
            return self._visit_json_value(node)
        return super().visit_call(node)

    def visit_join_expr(self, node: ast.JoinExpr) -> JoinExprResponse:
        if node.join_type is not None and node.join_type not in _TRINO_JOIN_TYPES:
            self._unsupported(
                "TRINO_JOIN_TYPE_UNSUPPORTED",
                f"Join type '{node.join_type}' is not supported in Trino mode.",
                node,
            )
        if node.constraint is not None and node.join_type in {None, "CROSS JOIN"}:
            self._unsupported(
                "TRINO_JOIN_CONSTRAINT_UNSUPPORTED",
                f"{node.join_type or 'FROM'} does not accept a join constraint in Trino mode.",
                node,
            )
        printing_joins: list[ast.JoinExpr] = self.__dict__.setdefault("_printing_joins", [])
        printing_joins.append(node)
        try:
            return super().visit_join_expr(node)
        finally:
            printing_joins.pop()

    def visit_field(self, node: ast.Field) -> str:
        printed = super().visit_field(node)
        default = self._outer_join_default(node)
        if default is None:
            return printed
        wrapped = f"coalesce({printed}, {default})"
        if isinstance(node.type, ast.FieldType) and self._is_projected_column(node):
            return f"{wrapped} AS {self._print_identifier(node.type.name)}"
        return wrapped

    def _outer_join_default(self, node: ast.Field) -> str | None:
        if not isinstance(node.type, ast.FieldType) or node.type.name.startswith(_INTERNAL_NAME_PREFIX):
            return None
        select = self._last_select()
        outer_join = self._outer_joins(select).get(id(node.type.table_type)) if select is not None else None
        field_type = self._resolve_type(node) if outer_join is not None else None
        if (
            outer_join is None
            or field_type is None
            or isinstance(field_type, ast.DateTimeType)
            or self._reads_direct_sql_column(node.type)
            or self._filter_rejects_default(node, field_type)
        ):
            return None
        if isinstance(field_type, _RESOLVER_UNSAFE_ITEM_TYPES) and not self._column_prints_resolved_type(
            outer_join.table, node.type.name
        ):
            return None
        return _array_read_default(field_type)

    def _outer_joins(self, select: ast.SelectQuery) -> dict[int, ast.JoinExpr]:
        printing_joins: list[ast.JoinExpr] = self.__dict__.get("_printing_joins", [])
        printing_join = printing_joins[-1] if printing_joins else None
        cache: dict[tuple[int, int], tuple[ast.SelectQuery, dict[int, ast.JoinExpr]]] = self.__dict__.setdefault(
            "_outer_joins_cache", {}
        )
        key = (id(select), id(printing_join))
        cached = cache.get(key)
        if cached is not None and cached[0] is select:
            return cached[1]
        outer_joins: dict[int, ast.JoinExpr] = {}
        joined: list[ast.JoinExpr] = []
        join = select.select_from
        while join is not None and join is not printing_join:
            join_type = (join.join_type or "").split()
            if "RIGHT" in join_type or "FULL" in join_type:
                outer_joins.update((id(earlier.type), earlier) for earlier in joined)
            if "LEFT" in join_type or "FULL" in join_type:
                outer_joins[id(join.type)] = join
            joined.append(join)
            join = join.next_join
        cache[key] = (select, outer_joins)
        return outer_joins

    def _reads_direct_sql_column(self, field_type: ast.FieldType) -> bool:
        backing_type = self._backing_field_type(field_type)
        table_type: ast.Type | None = backing_type.table_type if backing_type is not None else None
        while isinstance(table_type, (ast.TableAliasType, ast.ColumnAliasedTableType)):
            table_type = table_type.table_type
        return isinstance(table_type, ast.TableType) and isinstance(table_type.table, DirectSQLTable)

    def _cte_definition(self, table: ast.Field) -> ast.Expr | None:
        table_type = table.type.cte_table_type if isinstance(table.type, ast.CTETableAliasType) else table.type
        if not isinstance(table_type, ast.CTETableType):
            return None
        for parent in reversed(self.stack):
            if isinstance(parent, ast.SelectQuery) and parent.ctes and table_type.name in parent.ctes:
                return parent.ctes[table_type.name].expr
        return None

    def _column_prints_resolved_type(self, table: ast.Expr | None, name: str) -> bool:
        if isinstance(table, ast.Field) and isinstance(table.type, (ast.CTETableType, ast.CTETableAliasType)):
            table = self._cte_definition(table)
            if table is None:
                return False
        while isinstance(table, ast.SelectSetQuery):
            table = table.initial_select_query
        if not isinstance(table, ast.SelectQuery):
            return True
        column = next((column for column in table.select if _projection_name(column) == name), None)
        while isinstance(column, ast.Alias):
            column = column.expr
        if column is None:
            return False
        if not isinstance(column, ast.Field) or not isinstance(column.type, ast.FieldType):
            return self._prints_resolved_type(column)
        source = table.select_from
        while source is not None and source.type is not column.type.table_type:
            source = source.next_join
        if source is None:
            return self._prints_resolved_type(column)
        return self._column_prints_resolved_type(source.table, column.type.name)

    def _is_projected_column(self, node: ast.Field) -> bool:
        parent = self._parent_beyond_hidden_aliases()
        if not isinstance(parent, ast.SelectQuery):
            return False
        cache: dict[int, tuple[ast.SelectQuery, frozenset[int]]] = self.__dict__.setdefault("_projected_columns", {})
        cached = cache.get(id(parent))
        if cached is None or cached[0] is not parent:
            cached = (parent, frozenset(id(_without_hidden_aliases(column)) for column in parent.select))
            cache[id(parent)] = cached
        return id(node) in cached[1]

    def _filter_rejects_default(self, node: ast.Field, field_type: ast.ConstantType) -> bool:
        comparison = self._parent_beyond_hidden_aliases()
        if not isinstance(comparison, ast.CompareOperation) or comparison.op != ast.CompareOperationOp.Eq:
            return False
        left = _without_hidden_aliases(comparison.left)
        other = _without_hidden_aliases(comparison.right) if left is node else left
        default = _PYTHON_DEFAULTS.get(type(field_type))
        if (
            not isinstance(other, ast.Constant)
            or default is None
            or type(other.value) is not type(default)
            or other.value == default
        ):
            return False
        child: ast.AST = comparison
        for parent in reversed(self.stack[: self.stack.index(comparison)]):
            if isinstance(parent, ast.And):
                child = parent
                continue
            return isinstance(parent, ast.SelectQuery) and child in (parent.where, parent.prewhere)
        return False

    def _parent_beyond_hidden_aliases(self) -> ast.AST | None:
        for parent in reversed(self.stack[:-1]):
            if not (isinstance(parent, ast.Alias) and parent.hidden):
                return parent
        return None

    def visit_named_argument(self, node: ast.NamedArgument) -> NoReturn:
        self._unsupported(
            "TRINO_NAMED_ARGUMENT_UNSUPPORTED",
            "Named arguments are not supported in Trino mode.",
            node,
        )

    def visit_order_expr(self, node: ast.OrderExpr) -> str:
        if node.with_fill is not None:
            self._unsupported("TRINO_WITH_FILL_UNSUPPORTED", "WITH FILL is not supported in Trino mode.", node)
        return super().visit_order_expr(node)

    def _visit_with_hoisted_aggregates(self, node: ast.Call, aggregates: list[ast.Call]) -> str:
        hoisted: dict[tuple[object, ...], str] = self.__dict__["_hoisted_aggregates"]
        index = self.__dict__.get("_hoisted_aggregates_index", 0)
        self.__dict__["_hoisted_aggregates_index"] = index + 1
        variable = f"__hogql_aggregates_{index}"
        values: list[str] = []
        added: list[tuple[object, ...]] = []
        for aggregate in aggregates:
            key = expression_key(aggregate)
            if key in hoisted:
                continue
            values.append(self.visit(aggregate))
            hoisted[key] = f"{variable}[{len(values)}]"
            added.append(key)
        try:
            body = self.visit_call(node)
        finally:
            for key in added:
                del hoisted[key]
        return f"element_at(transform(ARRAY[ROW({', '.join(values)})], {variable} -> {body}), 1)"

    def _mixes_boolean_and_numeric(self, values: Sequence[ast.Expr]) -> bool:
        return any(isinstance(self._resolve_type(value), ast.BooleanType) for value in values) and any(
            self._is_numeric(value) for value in values
        )

    def _visit_branch_value(self, node: ast.Expr, as_integer: bool) -> str:
        rendered = self.visit(node)
        if as_integer and isinstance(self._resolve_type(node), ast.BooleanType):
            return f"CAST({rendered} AS INTEGER)"
        return rendered

    def _visit_predicate(self, node: ast.Expr) -> str:
        rendered = self.visit(node)
        return f"CAST({rendered} AS BOOLEAN)" if self._is_numeric(node) or self._is_dynamic_property(node) else rendered

    def _visit_filter_condition(self, node: ast.Expr) -> str:
        # ClickHouse keeps rows where the condition is any non-zero number, but Trino requires a boolean.
        return self._visit_predicate(node)

    def visit_and(self, node: ast.And) -> str:
        return "(" + " AND ".join(f"({self._visit_predicate(expr)})" for expr in node.exprs) + ")"

    def visit_or(self, node: ast.Or) -> str:
        return "(" + " OR ".join(f"({self._visit_predicate(expr)})" for expr in node.exprs) + ")"

    def visit_not(self, node: ast.Not) -> str:
        return f"(NOT {self._visit_predicate(node.expr)})"

    def visit_compare_operation(self, node: ast.CompareOperation) -> str:
        if node.op in (ast.CompareOperationOp.GlobalIn, ast.CompareOperationOp.GlobalNotIn):
            return self._visit_membership(node.left, node.right, negated=node.op == ast.CompareOperationOp.GlobalNotIn)
        if node.op in (ast.CompareOperationOp.In, ast.CompareOperationOp.NotIn) and not isinstance(
            node.right, (ast.SelectQuery, ast.SelectSetQuery, ast.Tuple)
        ):
            return self._visit_membership(node.left, node.right, negated=node.op == ast.CompareOperationOp.NotIn)
        if (
            isinstance(self._resolve_type(node.left), ast.ArrayType)
            and isinstance(node.right, ast.Constant)
            and node.right.value == "[]"
            and node.op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq)
        ):
            return self._get_compare_op(node.op, f"cardinality({self.visit(node.left)})", "0")
        left_type = self._resolve_type(node.left)
        right_type = self._resolve_type(node.right)
        if node.op in (ast.CompareOperationOp.In, ast.CompareOperationOp.NotIn) and isinstance(
            node.right, (ast.SelectQuery, ast.SelectSetQuery)
        ):
            right_scalar_type = self._subquery_scalar_type(node.right)
            if self._is_dynamic_property(node.left) and isinstance(
                right_scalar_type, (ast.IntegerType, ast.FloatType, ast.DecimalType)
            ):
                target = "BIGINT" if isinstance(right_scalar_type, ast.IntegerType) else "DOUBLE"
                return self._get_compare_op(
                    node.op, f"TRY_CAST({self.visit(node.left)} AS {target})", self.visit(node.right)
                )
            if isinstance(left_type, ast.StringType) and isinstance(
                right_scalar_type, (ast.IntegerType, ast.FloatType, ast.DecimalType)
            ):
                target = "BIGINT" if isinstance(right_scalar_type, ast.IntegerType) else "DOUBLE"
                return self._get_compare_op(
                    node.op, f"TRY_CAST({self.visit(node.left)} AS {target})", self.visit(node.right)
                )
            if self._is_numeric(node.left) and isinstance(right_scalar_type, ast.StringType):
                return self._get_compare_op(
                    node.op,
                    f"CAST({self.visit(node.left)} AS VARCHAR)",
                    self.visit(node.right),
                )
        if (
            node.op in (ast.CompareOperationOp.In, ast.CompareOperationOp.NotIn)
            and isinstance(node.right, ast.Tuple)
            and isinstance(left_type, (ast.DateType, ast.DateTimeType))
        ):
            target = "DATE" if isinstance(left_type, ast.DateType) else "TIMESTAMP"
            values = ", ".join(f"CAST({self.visit(value)} AS {target})" for value in node.right.exprs)
            return self._get_compare_op(node.op, self.visit(node.left), f"({values})")
        if node.op in (ast.CompareOperationOp.In, ast.CompareOperationOp.NotIn):
            return self._visit_membership(node.left, node.right, negated=node.op == ast.CompareOperationOp.NotIn)
        left_cast: str | None = None
        right_cast: str | None = None

        if isinstance(left_type, ast.UUIDType) and isinstance(right_type, ast.UUIDType):
            # Exported tables can store UUID columns as VARCHAR, while toUUID() yields a real UUID.
            # Keep native types when both sides are known UUIDs, so the connector can still push the predicate down.
            if not (self._is_native_uuid(node.left) and self._is_native_uuid(node.right)):
                left_cast = right_cast = "VARCHAR"
        elif isinstance(left_type, ast.UUIDType) and isinstance(right_type, ast.StringType):
            left_cast = "VARCHAR"
        elif isinstance(right_type, ast.UUIDType) and isinstance(left_type, ast.StringType):
            right_cast = "VARCHAR"
        elif isinstance(left_type, ast.DateTimeType) and isinstance(right_type, ast.StringType):
            right_cast = "TIMESTAMP"
        elif isinstance(right_type, ast.DateTimeType) and isinstance(left_type, ast.StringType):
            left_cast = "TIMESTAMP"
        elif isinstance(left_type, ast.DateType) and isinstance(right_type, ast.StringType):
            right_cast = "DATE"
        elif isinstance(right_type, ast.DateType) and isinstance(left_type, ast.StringType):
            left_cast = "DATE"
        elif isinstance(left_type, ast.DateTimeType) and isinstance(
            right_type, (ast.IntegerType, ast.FloatType, ast.DecimalType)
        ):
            right = f"from_unixtime(CAST({self.visit(node.right)} AS DOUBLE))"
            return self._get_compare_op(node.op, self.visit(node.left), right)
        elif isinstance(right_type, ast.DateTimeType) and isinstance(
            left_type, (ast.IntegerType, ast.FloatType, ast.DecimalType)
        ):
            left = f"from_unixtime(CAST({self.visit(node.left)} AS DOUBLE))"
            return self._get_compare_op(node.op, left, self.visit(node.right))
        elif self._is_dynamic_property(node.left) and isinstance(right_type, ast.BooleanType):
            left_cast = "BOOLEAN"
        elif self._is_dynamic_property(node.right) and isinstance(left_type, ast.BooleanType):
            right_cast = "BOOLEAN"
        elif isinstance(left_type, ast.StringType) and isinstance(right_type, ast.BooleanType):
            left_cast = "BOOLEAN"
        elif isinstance(right_type, ast.StringType) and isinstance(left_type, ast.BooleanType):
            right_cast = "BOOLEAN"
        elif isinstance(left_type, ast.BooleanType) and isinstance(right_type, ast.IntegerType):
            left_cast = "INTEGER"
        elif isinstance(right_type, ast.BooleanType) and isinstance(left_type, ast.IntegerType):
            right_cast = "INTEGER"
        elif self._is_numeric(node.left) and isinstance(right_type, ast.StringType):
            right_cast = "BIGINT" if isinstance(left_type, ast.IntegerType) else "DOUBLE"
        elif self._is_numeric(node.right) and isinstance(left_type, ast.StringType):
            left_cast = "BIGINT" if isinstance(right_type, ast.IntegerType) else "DOUBLE"
        else:
            return super().visit_compare_operation(node)

        left = self.visit(node.left)
        right = self.visit(node.right)
        if left_cast is not None:
            left = f"CAST({left} AS {left_cast})"
        if right_cast is not None:
            right = f"CAST({right} AS {right_cast})"
        return self._get_compare_op(node.op, left, right)

    def _visit_membership(self, left: ast.Expr, right: ast.Expr, *, negated: bool) -> str:
        if isinstance(right, ast.Array) and not right.exprs:
            return "TRUE" if negated else "FALSE"
        if not isinstance(right, (ast.Array, ast.Tuple, ast.SelectQuery, ast.SelectSetQuery)) and isinstance(
            self._resolve_type(right), ast.ArrayType
        ):
            result = f"contains({self.visit(right)}, {self.visit(left)})"
            return f"NOT ({result})" if negated else result
        return f"({self.visit(left)} {'NOT IN' if negated else 'IN'} {self._visit_in_values(right)})"

    def _visit_in_values(self, node: ast.Expr) -> str:
        if isinstance(node, ast.Array):
            return f"({', '.join(self.visit(value) for value in node.exprs)})"
        if isinstance(node, ast.Call) and node.name.lower() == "tuple":
            return f"({', '.join(self.visit(value) for value in node.args)})"
        return super()._visit_in_values(node)

    def _date_offset(self, left: ast.Expr, right: ast.Expr, *, subtract: bool) -> DateOffset | None:
        return date_offset(
            left, right, subtract=subtract, resolve_type=self._resolve_type, is_numeric=self._is_numeric_or_boolean
        )

    def _print_date_offset(self, offset: DateOffset) -> str:
        amount = self.visit(offset.amount)
        if isinstance(self._resolve_type(offset.amount), ast.BooleanType):
            amount = f"CAST({amount} AS BIGINT)"
        if offset.subtract:
            amount = f"-({amount})"
        return f"date_add('{offset.unit}', CAST({amount} AS BIGINT), {self.visit(offset.date)})"

    def visit_arithmetic_operation(self, node: ast.ArithmeticOperation) -> str:
        if node.op in (ast.ArithmeticOperationOp.Add, ast.ArithmeticOperationOp.Sub):
            offset = self._date_offset(node.left, node.right, subtract=node.op == ast.ArithmeticOperationOp.Sub)
            if offset is not None:
                return self._print_date_offset(offset)
        left = self.visit(node.left)
        right = self.visit(node.right)
        if node.op == ast.ArithmeticOperationOp.Div:
            return f"(CAST({left} AS DOUBLE) / CAST({right} AS DOUBLE))"
        lowered = False
        if isinstance(self._resolve_type(node.left), ast.BooleanType):
            left = f"CAST({left} AS INTEGER)"
            lowered = True
        if isinstance(self._resolve_type(node.right), ast.BooleanType):
            right = f"CAST({right} AS INTEGER)"
            lowered = True
        if (
            isinstance(node.right, ast.Call)
            and node.right.name.lower().startswith("tointerval")
            and isinstance(self._resolve_type(node.left), ast.StringType)
        ):
            left = f"CAST({left} AS TIMESTAMP)"
            lowered = True
        if self._is_dynamic_property(node.left) and self._is_numeric(node.right):
            left = f"CAST({left} AS DOUBLE)"
            lowered = True
        if self._is_dynamic_property(node.right) and self._is_numeric(node.left):
            right = f"CAST({right} AS DOUBLE)"
            lowered = True
        operators = {
            ast.ArithmeticOperationOp.Add: "+",
            ast.ArithmeticOperationOp.Sub: "-",
            ast.ArithmeticOperationOp.Mult: "*",
            ast.ArithmeticOperationOp.Mod: "%",
        }
        operator = operators.get(node.op)
        # Rendering operands again doubles work at each level and retains discarded bind values.
        if operator is not None:
            if node.op == ast.ArithmeticOperationOp.Mod and not lowered:
                return f"MOD({left}, {right})"
            return f"({left} {operator} {right})"
        raise ImpossibleASTError(f"Unknown ArithmeticOperationOp {node.op}")

    def _date_offset_of(self, node: ast.Expr) -> DateOffset | None:
        if isinstance(node, ast.ArithmeticOperation) and node.op in (
            ast.ArithmeticOperationOp.Add,
            ast.ArithmeticOperationOp.Sub,
        ):
            return self._date_offset(node.left, node.right, subtract=node.op == ast.ArithmeticOperationOp.Sub)
        if isinstance(node, ast.Call) and node.name.lower() in {"plus", "minus"} and len(node.args) == 2:
            return self._date_offset(node.args[0], node.args[1], subtract=node.name.lower() == "minus")
        return None

    def _resolve_type(self, node: ast.Expr) -> ast.ConstantType | None:
        # Lowerings ask for the same operand types at every nesting level, so uncached lookups grow exponentially.
        cache: dict[int, tuple[ast.Expr, ast.ConstantType | None]] = self.__dict__.setdefault("_resolved_types", {})
        cached = cache.get(id(node))
        if cached is not None and cached[0] is node:
            return cached[1]
        resolved = self._resolve_type_uncached(node)
        cache[id(node)] = (node, resolved)
        return resolved

    def _resolve_type_uncached(self, node: ast.Expr) -> ast.ConstantType | None:
        if isinstance(node, ast.Call) and node.name.lower() in TRINO_TUPLE_OPERATORS:
            if node.name.lower() == "tuplehammingdistance":
                return ast.IntegerType()
            return self._tuple_arithmetic_type(node)
        if isinstance(node, ast.Call) and node.name.lower() in _BOOLEAN_PRINTED_FUNCTIONS:
            return ast.BooleanType(nullable=node.name.lower() not in _NEVER_NULL_BOOLEAN_FUNCTIONS)
        offset = self._date_offset_of(node)
        if offset is not None:
            amount_type = self._resolve_type(offset.amount)
            return replace(
                offset.date_type, nullable=offset.date_type.nullable or bool(amount_type and amount_type.nullable)
            )
        moved_date_type = date_moved_by_whole_days(node, resolve_type=self._resolve_type)
        if moved_date_type is not None:
            return moved_date_type
        if isinstance(node, ast.Call) and node.name.lower() in _DATE_FUNCTIONS and node.args:
            argument_type = self._resolve_type(node.args[0])
            return ast.DateType(nullable=argument_type is None or argument_type.nullable)
        interval_type = self._interval_type(node)
        if interval_type is not None:
            return interval_type
        shared_branch_type = self._shared_branch_type(node)
        if shared_branch_type is not None:
            return shared_branch_type
        if isinstance(node, ast.Array):
            array_literal_type = self._array_literal_type(node)
            if array_literal_type is not None:
                return array_literal_type
        if isinstance(node, (ast.SelectQuery, ast.SelectSetQuery)):
            return self._subquery_scalar_type(node)
        if isinstance(node, ast.TypeCast) and isinstance(
            node.type.resolve_constant_type(self.context) if node.type is not None else None, ast.UnknownType
        ):
            # The resolver reads a cast to a ClickHouse type name such as Int32 as unknown on the Trino dialect.
            return infer_cast_constant_type(
                node.type_name, self._resolve_type(node.expr) or ast.UnknownType(), "clickhouse"
            )
        # Division always prints as a DOUBLE division, though the resolver can type divide() of integers as an integer.
        if (isinstance(node, ast.ArithmeticOperation) and node.op == ast.ArithmeticOperationOp.Div) or (
            isinstance(node, ast.Call) and node.name.lower() == "divide"
        ):
            division_type = node.type.resolve_constant_type(self.context) if node.type is not None else None
            return ast.FloatType(nullable=division_type.nullable if division_type is not None else True)
        operands = _arithmetic_operands(node)
        sides: tuple[ast.Expr, ast.Expr] | None = None
        if operands is not None and operands.op in (
            ast.ArithmeticOperationOp.Add,
            ast.ArithmeticOperationOp.Sub,
            ast.ArithmeticOperationOp.Mult,
        ):
            sides = (operands.left, operands.right)
        if (
            sides is not None
            and any(isinstance(self._resolve_type(side), ast.FloatType) for side in sides)
            # Date arithmetic prints as date_add, which keeps the date type.
            and not any(isinstance(self._resolve_type(side), (ast.DateType, ast.DateTimeType)) for side in sides)
        ):
            side_types = [self._resolve_type(side) for side in sides]
            return ast.FloatType(nullable=any(side_type is None or side_type.nullable for side_type in side_types))
        # ClickHouse rounding functions return their argument's type, but the function registry declares no signature.
        if isinstance(node, ast.Call) and node.name.lower() in {"floor", "ceil", "trunc", "round"} and node.args:
            argument_type = self._resolve_type(node.args[0])
            if isinstance(argument_type, (ast.IntegerType, ast.FloatType, ast.DecimalType)):
                return argument_type
        if isinstance(node, ast.Call) and node.name.lower() in {"coalesce", "ifnull", "nullif"}:
            if any(isinstance(self._resolve_type(arg), ast.BooleanType) for arg in node.args) and any(
                self._is_numeric(arg) for arg in node.args
            ):
                # Booleans print as integers here, so the other numeric arguments decide the common type.
                numeric_types = [self._resolve_type(arg) for arg in node.args]
                if node.name.lower() == "nullif":
                    # nullIf returns its first argument or NULL, so it keeps that type and is always nullable.
                    first_type = numeric_types[0]
                    if isinstance(first_type, (ast.FloatType, ast.DecimalType, ast.IntegerType)):
                        return replace(first_type, nullable=True)
                    return ast.IntegerType(nullable=True)
                # coalesce is NULL only when every argument is.
                nullable = all(numeric_type is None or numeric_type.nullable for numeric_type in numeric_types)
                for numeric_type in numeric_types:
                    if isinstance(numeric_type, (ast.FloatType, ast.DecimalType)):
                        return replace(numeric_type, nullable=nullable)
                return ast.IntegerType(nullable=nullable)
            if any(isinstance(self._resolve_type(arg), ast.BooleanType) for arg in node.args) and any(
                self._is_dynamic_property(arg) for arg in node.args
            ):
                return ast.BooleanType()
            if node.name.lower() != "nullif" and any(self._is_dynamic_property(arg) for arg in node.args):
                read_types = [
                    ast.StringType(nullable=True) if self._is_dynamic_property(arg) else self._resolve_type(arg)
                    for arg in node.args
                ]
                if all(isinstance(read_type, ast.StringType) for read_type in read_types):
                    return ast.StringType(nullable=all(read_type.nullable for read_type in read_types if read_type))
            argument_types = [self._resolve_type(arg) for arg in node.args]
            if any(isinstance(arg_type, ast.StringType) for arg_type in argument_types) and any(
                self._is_numeric(arg) for arg in node.args
            ):
                nullable = node.name.lower() == "nullif" or all(
                    arg_type is None or arg_type.nullable for arg_type in argument_types
                )
                return ast.StringType(nullable=nullable)
        if (
            isinstance(node, ast.Call)
            and node.name.lower() in _FIRST_ARGUMENT_TYPE_AGGREGATES
            and node.args
            and isinstance(node.type, ast.CallType)
            and isinstance(node.type.return_type, ast.IntegerType)
            and isinstance(self._resolve_type(node.args[0]), ast.BooleanType)
        ):
            # The resolver took the argument's integer type from a view column that holds a boolean expression.
            return ast.BooleanType(nullable=node.type.return_type.nullable)
        if isinstance(node, ast.ArrayAccess) and isinstance(node.type, ast.UnknownType):
            # The resolver types an element read off a CTE column as unknown, though the printer can see the array.
            array_type = self._resolve_type(node.array)
            if isinstance(array_type, ast.ArrayType) and not isinstance(array_type.item_type, ast.UnknownType):
                return array_type.item_type
        value_type = node.type
        merged_type: ast.ConstantType | None = None
        via_set_query = False
        seen: set[int] = set()
        while value_type is not None and id(value_type) not in seen:
            seen.add(id(value_type))
            if isinstance(value_type, ast.FieldAliasType):
                value_type = value_type.type
                continue
            if isinstance(value_type, ast.FieldType):
                table_type = value_type.table_type
                if isinstance(table_type, ast.CTETableAliasType):
                    table_type = table_type.cte_table_type
                if (
                    not via_set_query
                    and isinstance(table_type, ast.SelectViewType)
                    and table_type.select_query_type.has_child(value_type.name, self.context)
                ):
                    printed_body_type = self._projected_column_type(table_type.select_query_type, value_type.name)
                    if isinstance(printed_body_type, ast.IntegerType):
                        return printed_body_type
                    # An inlined view prints its body. ClickHouse types a comparison or AND there as UInt8, so the
                    # view's saved columns record an integer, but Trino types the same expression as boolean.
                    body_type = table_type.select_query_type.resolve_column_constant_type(value_type.name, self.context)
                    if isinstance(body_type, ast.BooleanType) or self._is_boolean_column(
                        table_type.select_query_type, value_type.name
                    ):
                        return ast.BooleanType(nullable=body_type.nullable)
                select_type: ast.Type | None = None
                if isinstance(table_type, (ast.CTETableType, ast.SelectQueryAliasType)):
                    select_type = table_type.select_query_type
                elif isinstance(table_type, (ast.SelectQueryType, ast.SelectSetQueryType)):
                    select_type = table_type
                column_scope = select_type
                while isinstance(select_type, ast.SelectSetQueryType) and select_type.types:
                    if merged_type is None and value_type.name in select_type.columns:
                        merged_type = select_type.columns[value_type.name].resolve_constant_type(self.context)
                    select_type = select_type.types[0]
                if isinstance(select_type, ast.SelectQueryType):
                    column_type = select_type.columns.get(value_type.name)
                    if column_type is not None:
                        column_constant_type = column_type.resolve_constant_type(self.context)
                        if (
                            isinstance(column_constant_type, ast.IntegerType)
                            and isinstance(column_scope, (ast.SelectQueryType, ast.SelectSetQueryType))
                            and self._is_boolean_column(column_scope, value_type.name)
                        ):
                            return ast.BooleanType(nullable=column_constant_type.nullable)
                        if isinstance(column_constant_type, ast.UnknownType) and not via_set_query:
                            projected = self._projected_expression(select_type, value_type.name)
                            projected_type = self._resolve_type(projected) if projected is not None else None
                            if projected_type is not None and not isinstance(projected_type, ast.UnknownType):
                                return projected_type
                        # The first branch's column stands for the set query only when all branches agree with it.
                        via_set_query = via_set_query or isinstance(column_scope, ast.SelectSetQueryType)
                        value_type = column_type
                        continue
                if isinstance(table_type, ast.ColumnAliasedTableType):
                    unnest_type = self._unnest_column_type(table_type, value_type.name)
                    if unnest_type is not None:
                        return unnest_type
            break
        if isinstance(value_type, ast.CallType) and value_type.name.lower() == "jsonextractarrayraw":
            return ast.ArrayType(item_type=ast.StringType())
        resolved = value_type.resolve_constant_type(self.context) if value_type is not None else None
        if isinstance(resolved, ast.StringArrayType):
            if isinstance(value_type, ast.FieldType) and self._is_text_backed_warehouse_column(value_type):
                return ast.StringType(nullable=True)
            stored_array = (
                self._stored_warehouse_array_type(value_type) if isinstance(value_type, ast.FieldType) else None
            )
            if stored_array is not None:
                return replace(stored_array, nullable=resolved.nullable)
            return ast.ArrayType(item_type=ast.StringType(), nullable=resolved.nullable)
        # A set query merges branch column types, which turns a curated string array into a plain array.
        if (
            isinstance(resolved, ast.ArrayType)
            and isinstance(value_type, ast.FieldType)
            and self._is_text_backed_warehouse_column(value_type)
        ):
            return ast.StringType(nullable=True)
        # Branches of different types are promoted, e.g. Date with DateTime, so the first branch is not the column type.
        if (
            merged_type is not None
            and not isinstance(merged_type, ast.UnknownType)
            and type(merged_type) is not type(resolved)
        ):
            return merged_type
        return resolved

    def _interval_type(self, node: ast.Expr) -> ast.IntervalType | None:
        operands = _arithmetic_operands(node)
        if operands is not None:
            return self._interval_arithmetic_type(operands)
        if isinstance(node, ast.Call) and node.name.lower() in _INTERVAL_PRESERVING_AGGREGATES and node.args:
            argument_type = self._resolve_type(node.args[0])
            if isinstance(argument_type, ast.IntervalType):
                return argument_type
        return None

    def _interval_arithmetic_type(self, operands: _ArithmeticOperands) -> ast.IntervalType | None:
        op = operands.op
        left_type = self._resolve_type(operands.left)
        right_type = self._resolve_type(operands.right)
        nullable = any(side_type is None or side_type.nullable for side_type in (left_type, right_type))
        dates = (ast.DateType, ast.DateTimeType)
        if op == ast.ArithmeticOperationOp.Sub and isinstance(left_type, dates) and isinstance(right_type, dates):
            return ast.IntervalType(nullable=nullable)
        if (
            op in (ast.ArithmeticOperationOp.Add, ast.ArithmeticOperationOp.Sub)
            and isinstance(left_type, ast.IntervalType)
            and isinstance(right_type, ast.IntervalType)
        ):
            return ast.IntervalType(nullable=nullable)
        if op == ast.ArithmeticOperationOp.Mult and (
            (isinstance(left_type, ast.IntervalType) and self._is_numeric(operands.right))
            or (isinstance(right_type, ast.IntervalType) and self._is_numeric(operands.left))
        ):
            return ast.IntervalType(nullable=nullable)
        return None

    def _shared_branch_type(self, node: ast.Expr) -> ast.BooleanType | ast.IntervalType | None:
        values = _branch_values(node)
        if values is None:
            return None
        typed_values = [value for value in values if not _is_null_constant(value)]
        value_types = [self._resolve_type(value) for value in typed_values]
        shared_type = next(
            (
                branch_type
                for branch_type in _BRANCH_PRESERVED_TYPES
                if value_types and all(isinstance(value_type, branch_type) for value_type in value_types)
            ),
            None,
        )
        if shared_type is None:
            return None
        nullable_values = [value_type is None or value_type.nullable for value_type in value_types]
        if isinstance(node, ast.Call) and node.name.lower() in {"coalesce", "ifnull"}:
            return shared_type(nullable=all(nullable_values))
        return shared_type(nullable=len(typed_values) < len(values) or any(nullable_values))

    def _array_literal_type(self, node: ast.Array) -> ast.ArrayType | None:
        typed_items = [item for item in node.exprs if not _is_null_constant(item)]
        item_types = [item_type for item in typed_items if (item_type := self._resolve_type(item)) is not None]
        if not item_types or len(item_types) < len(typed_items):
            return None
        first_type = item_types[0]
        if not all(type(item_type) is type(first_type) for item_type in item_types):
            return None
        resolved = node.type.resolve_constant_type(self.context) if node.type is not None else None
        if isinstance(resolved, ast.ArrayType) and type(resolved.item_type) is type(first_type):
            return None
        nullable = len(typed_items) < len(node.exprs) or any(item_type.nullable for item_type in item_types)
        return ast.ArrayType(nullable=False, item_type=replace(first_type, nullable=nullable))

    def _is_boolean_column(self, select_type: ast.SelectQueryType | ast.SelectSetQueryType, name: str) -> bool:
        # Column types record the resolver's view of an expression, which reads a view column as its saved integer
        # type. The printer types the projected expression itself, so a boolean behind a view keeps its type here.
        if isinstance(select_type, ast.SelectSetQueryType):
            # A set query promotes its branch types, so the column is boolean only when every branch is.
            return bool(select_type.types) and all(
                self._is_boolean_column(branch, name) for branch in select_type.types
            )
        return isinstance(self._projected_column_type(select_type, name), ast.BooleanType)

    def _projected_column_type(
        self, select_type: ast.SelectQueryType | ast.SelectSetQueryType, name: str
    ) -> ast.ConstantType | None:
        if not isinstance(select_type, ast.SelectQueryType):
            return None
        projected = self._projected_expression(select_type, name)
        return self._resolve_type(projected) if projected is not None else None

    def _projected_expression(self, select_type: ast.SelectQueryType, name: str) -> ast.Expr | None:
        query = self._select_query_node(select_type)
        position = self._projection_position(query, name) if query is not None else None
        if query is None or position is None:
            return None
        projection = query.select[position]
        return projection.expr if isinstance(projection, ast.Alias) else projection

    def _projection_position(self, query: ast.SelectQuery, name: str) -> int | None:
        for position, projection in enumerate(query.select):
            if isinstance(projection, ast.Alias) and projection.alias == name:
                return position
            if isinstance(projection, ast.Field) and projection.chain and projection.chain[-1] == name:
                return position
        return None

    def _select_query_node(self, select_type: ast.SelectQueryType) -> ast.SelectQuery | None:
        index = self._select_query_index()
        query = index.by_type.get(id(select_type)) if index is not None else None
        return query if query is not None and query.type is select_type else None

    def _select_query_index(self) -> _SelectQueryIndex | None:
        if not self.stack:
            return None
        root = self.stack[0]
        cached = self.__dict__.get("_select_query_index_cache")
        if cached is None or cached[0] is not root:
            index = _SelectQueryIndex()
            index.visit(root)
            cached = (root, index)
            self.__dict__["_select_query_index_cache"] = cached
        return cached[1]

    def _is_text_backed_warehouse_column(self, field_type: ast.FieldType) -> bool:
        # Curated source schemas type some JSON text columns as arrays, but the synced column is text.
        stored_type = self._stored_warehouse_column_type(field_type)
        return stored_type is not None and not stored_type.removeprefix("Nullable(").startswith("Array(")

    def _stored_warehouse_array_type(self, field_type: ast.FieldType) -> ast.ArrayType | None:
        stored_type = self._stored_warehouse_column_type(field_type)
        if stored_type is None:
            return None
        array_type = infer_cast_constant_type(stored_type, ast.UnknownType(), "clickhouse")
        if not isinstance(array_type, ast.ArrayType) or not isinstance(array_type.item_type, _SCALAR_ARRAY_ITEM_TYPES):
            return None
        return array_type

    def _stored_warehouse_column_type(self, field_type: ast.FieldType) -> str | None:
        backing_type = self._backing_field_type(field_type)
        if backing_type is None or not isinstance(backing_type.table_type, ast.BaseTableType):
            return None
        table = backing_type.table_type.resolve_database_table(self.context)
        if not isinstance(table, S3Table) or not table.structure:
            return None
        field = backing_type.resolve_database_field(self.context)
        if not isinstance(field, DatabaseField):
            return None
        match = re.search(rf"(?:^|,)\s*`{re.escape(field.name)}`\s+(.+?)(?=,\s*`|$)", table.structure)
        return match.group(1).strip() if match is not None else None

    def _backing_field_type(self, field_type: ast.FieldType) -> ast.FieldType | None:
        # Derived tables (explicit subqueries, CTEs, ANY JOIN dedupe wrappers) hide the stored column behind projections.
        current: ast.Type | None = field_type
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, ast.FieldAliasType):
                current = current.type
                continue
            if not isinstance(current, ast.FieldType):
                return None
            table_type = current.table_type
            if isinstance(table_type, ast.CTETableAliasType):
                table_type = table_type.cte_table_type
            select_type: ast.Type | None = table_type
            if isinstance(table_type, (ast.CTETableType, ast.SelectQueryAliasType)):
                select_type = table_type.select_query_type
            elif not isinstance(table_type, (ast.SelectQueryType, ast.SelectSetQueryType)):
                return current
            # A set query's columns take their names from the first branch.
            while isinstance(select_type, ast.SelectSetQueryType) and select_type.types:
                select_type = select_type.types[0]
            current = select_type.columns.get(current.name) if isinstance(select_type, ast.SelectQueryType) else None
        return None

    def _unnest_column_type(self, table_type: ast.ColumnAliasedTableType, column: str) -> ast.ConstantType | None:
        # UNNEST output columns are untyped in the schema; their type is the matching row field of the unnested array.
        if not isinstance(table_type.table_type, ast.TableType) or not isinstance(
            table_type.table_type.table, TrinoUnnestTable
        ):
            return None
        join = self._unnest_join(table_type)
        if join is None or not join.table_args or not join.column_aliases or column not in join.column_aliases:
            return None
        rows_expr = join.table_args[0]
        index = join.column_aliases.index(column)
        # `arrayJoin(arr)` lowers to `arrayMap(v -> tuple(v), arr)`, typed before a CTE source column was known.
        if (
            index == 0
            and isinstance(rows_expr, ast.Call)
            and rows_expr.name == "arrayMap"
            and len(rows_expr.args) == 2
            and isinstance(rows_expr.args[0], ast.Lambda)
            and isinstance(rows_expr.args[0].expr, ast.Tuple)
            and len(rows_expr.args[0].expr.exprs) == 1
            and isinstance(rows_expr.args[0].expr.exprs[0], ast.Field)
            and rows_expr.args[0].expr.exprs[0].chain == list(rows_expr.args[0].args)
        ):
            source = self._resolve_type(rows_expr.args[1])
            if isinstance(source, ast.ArrayType) and not isinstance(source.item_type, ast.UnknownType):
                return source.item_type
        rows = self._resolve_type(rows_expr)
        if (
            isinstance(rows, ast.ArrayType)
            and isinstance(rows.item_type, ast.TupleType)
            and index < len(rows.item_type.item_types)
        ):
            item_type = rows.item_type.item_types[index]
            if not isinstance(item_type, ast.UnknownType):
                return item_type
        return None

    def _unnest_join(self, table_type: ast.ColumnAliasedTableType) -> ast.JoinExpr | None:
        for scope in reversed(self.stack):
            if not isinstance(scope, ast.SelectQuery):
                continue
            join = scope.select_from
            while join is not None:
                if join.alias == table_type.alias and join.table_args and join.column_aliases:
                    return join
                join = join.next_join
        # A column read through a CTE or subquery points at an UNNEST outside the current scope chain.
        if not self.stack:
            return None
        finder = _JoinByTypeFinder(table_type)
        finder.visit(self.stack[0])
        return finder.found

    def _subquery_scalar_type(self, node: ast.SelectQuery | ast.SelectSetQuery) -> ast.ConstantType | None:
        if isinstance(node, ast.SelectSetQuery):
            branches = [
                node.initial_select_query,
                *(subsequent.select_query for subsequent in node.subsequent_select_queries),
            ]
            types = [self._subquery_scalar_type(branch) for branch in branches]
            # A set query of a Date and a DateTime branch yields a DateTime, so the first branch alone is wrong.
            if all(isinstance(t, (ast.DateType, ast.DateTimeType)) for t in types) and not all(
                isinstance(t, type(types[0])) for t in types
            ):
                return ast.DateTimeType(nullable=any(t is not None and t.nullable for t in types))
            return types[0]
        if not node.select:
            return None
        expression = node.select[0]
        while isinstance(expression, ast.Alias):
            expression = expression.expr
        return self._resolve_type(expression)

    def _is_native_uuid(self, node: ast.Expr) -> bool:
        while isinstance(node, ast.Alias):
            node = node.expr
        if isinstance(node, ast.Call):
            return node.name.lower() == "touuid"
        field_type = node.type
        while isinstance(field_type, ast.FieldAliasType):
            field_type = field_type.type
        if not isinstance(field_type, ast.FieldType) or not isinstance(field_type.table_type, ast.BaseTableType):
            return False
        # Only a direct Trino table declares its physical column types; other tables may store UUIDs as VARCHAR.
        return isinstance(field_type.table_type.resolve_database_table(self.context), DirectTrinoTable) and isinstance(
            field_type.resolve_database_field(self.context), UUIDDatabaseField
        )

    def _is_dynamic_property(self, node: ast.Expr) -> bool:
        while isinstance(node, ast.Alias):
            node = node.expr
        return isinstance(node, ast.PropertyAccess)

    def _is_integer_operand(self, node: ast.Expr) -> bool:
        while isinstance(node, ast.Alias):
            node = node.expr
        if isinstance(self._resolve_type(node), (ast.IntegerType, ast.BooleanType)):
            return True
        # The resolver loses array columns of derived tables, but these always return an integer in ClickHouse.
        if isinstance(node, ast.Call) and node.name.lower() in {"length", "lengthutf8", "empty", "notempty"}:
            return True
        if isinstance(node, ast.ArithmeticOperation) and node.op in {
            ast.ArithmeticOperationOp.Add,
            ast.ArithmeticOperationOp.Sub,
            ast.ArithmeticOperationOp.Mult,
            ast.ArithmeticOperationOp.Mod,
        }:
            return self._is_integer_operand(node.left) and self._is_integer_operand(node.right)
        return False

    def _numeric_aggregate_value(self, node: ast.Expr) -> ast.Expr | None:
        # A property is typed as text, though a numeric property definition makes ClickHouse read it as a number.
        if self._is_dynamic_property(node):
            return ast.TypeCast(expr=node, type_name="double")
        value_type = self._resolve_type(node)
        if isinstance(value_type, ast.StringType):
            return ast.TryCast(expr=node, type_name="double")
        if isinstance(value_type, ast.BooleanType):
            return ast.TypeCast(expr=node, type_name="bigint")
        return None

    def _is_numeric(self, node: ast.Expr) -> bool:
        return isinstance(self._resolve_type(node), (ast.IntegerType, ast.FloatType, ast.DecimalType))

    def _is_numeric_or_boolean(self, node: ast.Expr) -> bool:
        return self._is_numeric(node) or isinstance(self._resolve_type(node), ast.BooleanType)

    def _visit_internal_integer_cast(self, node: ast.Call) -> str:
        if len(node.args) != 1:
            self._invalid_function_arguments(node, f"{node.name} expects exactly 1 argument in Trino mode.")
        casts = {
            "_toint8": ("TINYINT", -(2**7), 2**7 - 1),
            "_toint16": ("SMALLINT", -(2**15), 2**15 - 1),
            "_toint32": ("INTEGER", -(2**31), 2**31 - 1),
            "_toint64": ("BIGINT", -(2**63), 2**63 - 1),
        }
        target, minimum, maximum = casts[node.name.lower()]
        value = node.args[0]
        if isinstance(value, ast.Constant) and isinstance(value.value, int) and not minimum <= value.value <= maximum:
            self._unsupported(
                "TRINO_FUNCTION_UNSUPPORTED",
                f"{node.name} constant is outside the Trino {target} range.",
                node,
            )
        return f"CAST({self.visit(value)} AS {target})"

    def _visit_accurate_cast(self, node: ast.Call, *, nullable: bool) -> str:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, f"{node.name} expects a value and target type in Trino mode.")
        target = node.args[1]
        if not isinstance(target, ast.Constant) or not isinstance(target.value, str):
            self._unsupported(
                "TRINO_CAST_TARGET_UNSUPPORTED",
                f"{node.name} requires a constant target type in Trino mode.",
                node,
            )
        type_name = target.value
        while type_name.lower().startswith("nullable(") and type_name.endswith(")"):
            type_name = type_name[9:-1]
        simple_types = {
            "bool": "BOOLEAN",
            "boolean": "BOOLEAN",
            "date": "DATE",
            "datetime": "TIMESTAMP",
            "float32": "REAL",
            "float64": "DOUBLE",
            "int8": "TINYINT",
            "int16": "SMALLINT",
            "int32": "INTEGER",
            "int64": "BIGINT",
            "string": "VARCHAR",
            "uint8": "SMALLINT",
            "uint16": "INTEGER",
            "uint32": "BIGINT",
            "uint64": "DECIMAL(20, 0)",
            "uuid": "UUID",
        }
        trino_type = simple_types.get(type_name.lower())
        decimal_match = re.fullmatch(r"decimal(32|64|128|256)\((\d+)\)", type_name, re.IGNORECASE)
        if decimal_match is not None:
            decimal_bits, scale = int(decimal_match.group(1)), int(decimal_match.group(2))
            if scale <= min(CLICKHOUSE_DECIMAL_MAX_SCALE[decimal_bits], TRINO_DECIMAL_MAX_PRECISION):
                trino_type = f"DECIMAL({TRINO_DECIMAL_MAX_PRECISION}, {scale})"
        if trino_type is None:
            self._unsupported(
                "TRINO_CAST_TARGET_UNSUPPORTED",
                f"accurateCastOrNull target type '{target.value}' is not supported in Trino mode.",
                node,
            )
        value = "__hogql_accurate_cast_value"
        source_type = self._resolve_type(node.args[0])
        normalized_type = type_name.lower()
        integer_bounds = {
            "int8": (-(2**7), 2**7 - 1),
            "int16": (-(2**15), 2**15 - 1),
            "int32": (-(2**31), 2**31 - 1),
            "int64": (-(2**63), 2**63 - 1),
            "uint8": (0, 2**8 - 1),
            "uint16": (0, 2**16 - 1),
            "uint32": (0, 2**32 - 1),
            "uint64": (0, 2**64 - 1),
        }
        if normalized_type in integer_bounds:
            minimum, maximum = integer_bounds[normalized_type]
            decimal_value = f"TRY_CAST({value} AS DECIMAL(38, 18))"
            valid = (
                f"{decimal_value} BETWEEN DECIMAL '{minimum}' AND DECIMAL '{maximum}' "
                f"AND {decimal_value} = truncate({decimal_value})"
            )
            if isinstance(source_type, ast.StringType):
                valid = f"{value} = trim({value}) AND {valid}"
            converted = f"CAST({decimal_value} AS {trino_type})"
        elif decimal_match is not None and decimal_bits in CLICKHOUSE_DECIMAL_INT_BACKED_BITS:
            converted = _truncated_decimal_cast(value, source_type, scale, trino_type)
            decimal_minimum, decimal_maximum = (
                Decimal(bound).scaleb(-scale) for bound in integer_bounds[f"int{decimal_bits}"]
            )
            valid = f"{converted} BETWEEN DECIMAL '{decimal_minimum:f}' AND DECIMAL '{decimal_maximum:f}'"
        elif normalized_type in {"bool", "boolean"} and isinstance(
            source_type, (ast.IntegerType, ast.FloatType, ast.DecimalType)
        ):
            valid = "TRUE"
            converted = f"({value} <> 0)"
        else:
            converted = f"TRY_CAST({value} AS {trino_type})"
            valid = f"{converted} IS NOT NULL"
            if normalized_type in {"bool", "boolean"} and isinstance(source_type, ast.StringType):
                valid = f"{value} = trim({value}) AND regexp_like({value}, '(?i)^(?:true|false|0|1)$')"
        fallback = "NULL" if nullable else f"fail('Value cannot be safely converted to {type_name}')"
        result = f"IF({value} IS NULL, CAST(NULL AS {trino_type}), IF({valid}, {converted}, {fallback}))"
        return f"element_at(transform(ARRAY[{self.visit(node.args[0])}], {value} -> {result}), 1)"

    def _visit_format(self, node: ast.Call) -> str:
        if len(node.args) < 2:
            self._invalid_function_arguments(node, "format expects a template and at least one value in Trino mode.")
        template = node.args[0]
        if not isinstance(template, ast.Constant) or not isinstance(template.value, str):
            self._unsupported(
                "TRINO_FORMAT_TEMPLATE_UNSUPPORTED",
                "format requires a constant template in Trino mode.",
                node,
            )
        parts: list[str] = []
        argument_index = 1
        try:
            parsed = Formatter().parse(template.value)
            for literal, field_name, format_spec, conversion in parsed:
                if literal:
                    parts.append(self.visit(ast.Constant(value=literal)))
                if field_name is None:
                    continue
                if field_name or format_spec or conversion:
                    self._unsupported(
                        "TRINO_FORMAT_TEMPLATE_UNSUPPORTED",
                        "format supports only empty placeholders and escaped braces in Trino mode.",
                        node,
                    )
                if argument_index >= len(node.args):
                    self._invalid_function_arguments(node, "format has more placeholders than values in Trino mode.")
                argument = node.args[argument_index]
                argument_type = self._resolve_type(argument)
                if not isinstance(
                    argument_type,
                    (ast.BooleanType, ast.DateType, ast.DateTimeType, ast.IntegerType, ast.StringType, ast.UUIDType),
                ):
                    self._unsupported(
                        "TRINO_FORMAT_VALUE_TYPE_UNSUPPORTED",
                        "format supports Boolean, Date, DateTime, Integer, String, and UUID values in Trino mode.",
                        argument,
                    )
                parts.append(f"CAST({self.visit(argument)} AS VARCHAR)")
                argument_index += 1
        except ValueError:
            self._unsupported(
                "TRINO_FORMAT_TEMPLATE_UNSUPPORTED",
                "format received an invalid brace sequence in Trino mode.",
                node,
            )
        if not parts:
            return self.visit(ast.Constant(value=""))
        return parts[0] if len(parts) == 1 else f"concat({', '.join(parts)})"

    def _known_decimal_scale(self, node: ast.Expr) -> int | None:
        cache: dict[int, tuple[ast.Expr, int | None]] = self.__dict__.setdefault("_decimal_scales", {})
        cached = cache.get(id(node))
        if cached is not None and cached[0] is node:
            return cached[1]
        scale = self._known_decimal_scale_uncached(node)
        cache[id(node)] = (node, scale)
        return scale

    def _known_decimal_scale_uncached(self, node: ast.Expr) -> int | None:
        if isinstance(node, ast.Alias):
            return self._known_decimal_scale(node.expr)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool):
                return None
            if isinstance(node.value, int):
                return 0
            if isinstance(node.value, float):
                return max(0, len(str(node.value).partition(".")[2]))
            return None
        if isinstance(node, ast.Field):
            return self._field_decimal_scale(node)
        if isinstance(node, ast.Call):
            return self._call_decimal_scale(node)
        if isinstance(node, ast.ArithmeticOperation) and node.op in SCALE_KEEPING_ARITHMETIC_OPS:
            return self._max_decimal_scale([node.left, node.right])
        return None

    def _call_decimal_scale(self, node: ast.Call) -> int | None:
        name = node.name.lower()
        if name == "todecimal" and len(node.args) == 2:
            return constant_integer(node.args[1])
        if name == "accuratecastornull" and len(node.args) == 2:
            target = node.args[1]
            if isinstance(target, ast.Constant) and isinstance(target.value, str):
                return clickhouse_decimal_scale(target.value)
            return None
        if name in {"multiplydecimal", "dividedecimal"} and len(node.args) in {2, 3}:
            if len(node.args) == 3:
                return constant_integer(node.args[2])
            return self._max_decimal_scale(node.args)
        if name in DECIMAL_ROUNDING_FUNCTIONS and node.args:
            return self._known_decimal_scale(node.args[0])
        if name in LARGEST_SCALE_FUNCTIONS:
            return self._max_decimal_scale(node.args)
        branch_values = _branch_values(node)
        if branch_values is not None:
            return self._max_decimal_scale(branch_values)
        return None

    def _max_decimal_scale(self, values: Sequence[ast.Expr]) -> int | None:
        typed_values = [value for value in values if not (isinstance(value, ast.Constant) and value.value is None)]
        scales = [self._known_decimal_scale(value) for value in typed_values]
        if not scales or None in scales:
            return None
        return max(scale for scale in scales if scale is not None)

    def _field_decimal_scale(self, node: ast.Field) -> int | None:
        field_type = node.type
        if isinstance(field_type, ast.FieldAliasType):
            index = self._select_query_index()
            aliased = index.aliased_expressions.get(id(field_type)) if index is not None else None
            return self._known_decimal_scale(aliased) if aliased is not None else None
        if not isinstance(field_type, ast.FieldType):
            return None
        projected = self._derived_column_expressions(field_type)
        if projected is not None:
            return self._max_decimal_scale(projected)
        database_field = field_type.resolve_database_field(self.context)
        return database_field.scale if isinstance(database_field, DecimalDatabaseField) else None

    def _derived_column_expressions(self, field_type: ast.FieldType) -> list[ast.Expr] | None:
        table_type: ast.Type = field_type.table_type
        if isinstance(table_type, ast.CTETableAliasType):
            table_type = table_type.cte_table_type
        if isinstance(table_type, (ast.CTETableType, ast.SelectQueryAliasType)):
            table_type = table_type.select_query_type
        if isinstance(table_type, ast.SelectQueryType):
            projected = self._projected_expression(table_type, field_type.name)
            return [projected] if projected is not None else None
        if not isinstance(table_type, ast.SelectSetQueryType):
            return None
        branches = [self._select_query_node(branch) for branch in _set_query_branch_types(table_type)]
        if not branches or any(branch is None for branch in branches):
            return None
        queries = [branch for branch in branches if branch is not None]
        position = self._projection_position(queries[0], field_type.name)
        if position is None or any(len(query.select) <= position for query in queries):
            return None
        projections = [query.select[position] for query in queries]
        return [projection.expr if isinstance(projection, ast.Alias) else projection for projection in projections]

    def _visit_multiply_decimal(self, node: ast.Call) -> str:
        if len(node.args) not in {2, 3}:
            self._invalid_function_arguments(node, "multiplyDecimal expects two values and an optional scale.")
        scale = self._call_decimal_scale(node)
        if scale is None:
            message = (
                "multiplyDecimal requires a constant result scale in Trino mode."
                if len(node.args) == 3
                else "multiplyDecimal requires a result scale when operand scales cannot be inferred in Trino mode."
            )
            self._unsupported("TRINO_DECIMAL_SCALE_UNSUPPORTED", message, node)
        if not 0 <= scale <= 38:
            self._unsupported(
                "TRINO_DECIMAL_SCALE_UNSUPPORTED",
                "multiplyDecimal requires a result scale between 0 and 38 in Trino mode.",
                node,
            )
        return f"CAST(({self.visit(node.args[0])} * {self.visit(node.args[1])}) AS DECIMAL(38, {scale}))"

    def _visit_convert_currency(self, node: ast.Call) -> str:
        if len(node.args) not in {3, 4}:
            self._invalid_function_arguments(
                node, "convertCurrency expects source currency, target currency, amount, and an optional date."
            )
        locator = self.context.trino_table_locators.get("exchange_rate")
        if locator is None:
            self._unsupported(
                "TRINO_EXCHANGE_RATE_TABLE_REQUIRED",
                "convertCurrency requires an exchange_rate table locator in Trino mode.",
                node,
            )
        table = ".".join(self._print_identifier(part) for part in locator)
        from_currency, to_currency, amount = (self.visit(arg) for arg in node.args[:3])
        date = f"CAST({self.visit(node.args[3])} AS DATE)" if len(node.args) == 4 else "CURRENT_DATE"
        scale = EXCHANGE_RATE_DECIMAL_PRECISION
        zero = f"CAST(0 AS DECIMAL(38, {scale}))"

        def rate(currency: str, alias: str) -> str:
            return (
                f"coalesce((SELECT max_by(CAST({alias}.rate AS DECIMAL(38, {scale})), {alias}.date) "
                f"FROM {table} AS {alias} WHERE {alias}.currency = {currency} AND {alias}.date <= {date}), {zero})"
            )

        from_rate = rate(from_currency, "__hogql_from_rate")
        to_rate = rate(to_currency, "__hogql_to_rate")
        decimal_amount = f"CAST({amount} AS DECIMAL(38, {scale}))"
        return (
            f"CASE WHEN {from_currency} = {to_currency} THEN {decimal_amount} "
            f"WHEN {from_rate} = {zero} THEN {zero} "
            f"ELSE CAST(({decimal_amount} / NULLIF({from_rate}, {zero})) * {to_rate} AS DECIMAL(38, {scale})) END"
        )

    def _visit_divide_decimal_with_scale(self, node: ast.Call) -> str:
        scale = node.args[2]
        if (
            not isinstance(scale, ast.Constant)
            or isinstance(scale.value, bool)
            or not isinstance(scale.value, int)
            or not 0 <= scale.value <= 38
        ):
            self._unsupported(
                "TRINO_DECIMAL_SCALE_UNSUPPORTED",
                "divideDecimal requires a constant result scale between 0 and 38 in Trino mode.",
                node,
            )
        return f"CAST(({self.visit(node.args[0])} / {self.visit(node.args[1])}) AS DECIMAL(38, {scale.value}))"

    def _json_default(self, node: ast.Call, expression: str, default: str) -> str:
        result = f"coalesce(TRY({expression}), {default})"
        source_type = self._resolve_type(node.args[0])
        if source_type is not None and source_type.nullable:
            return f"IF({self.visit(node.args[0])} IS NULL, NULL, {result})"
        return result

    @staticmethod
    def _json_type_default(target: str) -> str:
        if target.startswith("ARRAY"):
            return f"CAST(ARRAY[] AS {target})"
        if target.startswith("MAP"):
            return f"CAST(map(ARRAY[], ARRAY[]) AS {target})"
        if target == "VARCHAR":
            return "''"
        if target == "BOOLEAN":
            return "false"
        return f"CAST(0 AS {target})"

    def _visit_json_extract(self, node: ast.Call) -> str:
        name = node.name.lower()
        path: str | None
        if name == "jsonextractarrayraw" and len(node.args) == 1:
            source = self.visit(node.args[0])
            value = self._print_identifier("__hogql_json_value")
            extracted = (
                f"transform(CAST(json_parse(CAST({source} AS VARCHAR)) AS ARRAY(JSON)), "
                f"{value} -> json_format({value}))"
            )
            return self._json_default(node, extracted, "CAST(ARRAY[] AS ARRAY(VARCHAR))")
        if not node.args or (name == "jsonextract" and len(node.args) < 2):
            self._invalid_function_arguments(node, f"{node.name} expects a JSON expression and key path in Trino mode.")
        if name == "jsonextract":
            return self._visit_typed_json_extract(node)
        if any(not isinstance(key, ast.Constant) for key in node.args[1:]):
            if any(self._is_json_array_index(key) for key in node.args[1:]):
                extracted = self._visit_json_path(self.visit(node.args[0]), node.args[1:])
            else:
                extracted = self.visit(node.args[0])
                for key in node.args[1:]:
                    if isinstance(key, ast.Constant) and isinstance(key.value, (str, int)):
                        path = self._json_path([key.value])
                    else:
                        path = self._dynamic_json_key_path(key)
                    extracted = f"json_extract({extracted}, {path})"
            if name == "jsonextractraw":
                return self._json_default(node, f"json_format({extracted})", "''")
            scalar = f"json_extract_scalar({extracted}, '$')"
            casts = {
                "jsonextractint": "BIGINT",
                "jsonextractuint": "DECIMAL(20, 0)",
                "jsonextractfloat": "DOUBLE",
                "jsonextractbool": "BOOLEAN",
            }
            target_type = casts.get(name)
            if target_type is None:
                return self._json_default(node, scalar, "''")
            return self._json_default(node, f"CAST({scalar} AS {target_type})", self._json_type_default(target_type))
        path_members: list[str | int] = []
        for key in node.args[1:]:
            if not isinstance(key, ast.Constant) or not isinstance(key.value, (str, int)):
                self._unsupported(
                    "TRINO_JSON_DYNAMIC_PATH_UNSUPPORTED",
                    f"{node.name} requires a constant key path in Trino mode.",
                    node,
                )
            path_members.append(key.value)
        source = self.visit(node.args[0])
        has_array_index = any(self._is_json_array_index(key) for key in node.args[1:])
        path = None if has_array_index else self._json_path(path_members)
        extracted = (
            self._visit_json_path(source, node.args[1:]) if has_array_index else f"json_extract({source}, {path})"
        )
        if name == "jsonextractarrayraw":
            value = self._print_identifier("__hogql_json_value")
            converted = f"transform(CAST({extracted} AS ARRAY(JSON)), {value} -> json_format({value}))"
            return self._json_default(node, converted, "CAST(ARRAY[] AS ARRAY(VARCHAR))")
        if name == "jsonextractraw":
            return self._json_default(node, f"json_format({extracted})", "''")
        scalar = (
            f"json_extract_scalar({extracted}, '$')" if has_array_index else f"json_extract_scalar({source}, {path})"
        )
        casts = {
            "jsonextractint": "BIGINT",
            "jsonextractuint": "DECIMAL(20, 0)",
            "jsonextractfloat": "DOUBLE",
            "jsonextractbool": "BOOLEAN",
        }
        target_type = casts.get(name)
        if target_type is None:
            return self._json_default(node, scalar, "''")
        return self._json_default(node, f"CAST({scalar} AS {target_type})", self._json_type_default(target_type))

    def _visit_typed_json_extract(self, node: ast.Call) -> str:
        type_arg = node.args[-1]
        if not isinstance(type_arg, ast.Constant) or not isinstance(type_arg.value, str):
            self._unsupported(
                "TRINO_JSON_DYNAMIC_TARGET_TYPE_UNSUPPORTED",
                "JSONExtract requires a constant target type in Trino mode.",
                node,
            )
        target = self._trino_json_type(type_arg.value, node)
        keys = node.args[1:-1]
        for key in keys:
            if isinstance(key, ast.Constant) and not isinstance(key.value, (str, int)):
                self._unsupported(
                    "TRINO_JSON_DYNAMIC_PATH_UNSUPPORTED",
                    "JSONExtract requires string or integer keys in Trino mode.",
                    node,
                )
        source = self.visit(node.args[0])
        walks_path = any(self._is_json_array_index(key) or not isinstance(key, ast.Constant) for key in keys)
        extracted = self._visit_json_path(source, keys) if walks_path else None
        path = None if walks_path else self._json_path([key.value for key in keys if isinstance(key, ast.Constant)])
        if target.startswith("MAP(VARCHAR, "):
            value_type = target[len("MAP(VARCHAR, ") : -1]
            if value_type in {
                "VARCHAR",
                "BOOLEAN",
                "REAL",
                "DOUBLE",
                "TINYINT",
                "SMALLINT",
                "INTEGER",
                "BIGINT",
                "DECIMAL(20, 0)",
            }:
                raw = (
                    f"CAST({extracted} AS MAP(VARCHAR, JSON))"
                    if extracted
                    else f"CAST(json_extract({source}, {path}) AS MAP(VARCHAR, JSON))"
                )
                converted = self._convert_json_scalar("__hogql_json_value", value_type)
                if "nullable(" not in type_arg.value.lower():
                    default = "''" if value_type == "VARCHAR" else "false" if value_type == "BOOLEAN" else "0"
                    converted = f"coalesce({converted}, CAST({default} AS {value_type}))"
                result = f"transform_values({raw}, (__hogql_json_key, __hogql_json_value) -> {converted})"
                return self._json_default(node, result, self._json_type_default(target))
        default = (
            f"CAST(NULL AS {target})"
            if type_arg.value.strip().lower().startswith("nullable(")
            else self._json_type_default(target)
        )
        if extracted:
            value = extracted if target.startswith(("ARRAY", "MAP")) else f"json_extract_scalar({extracted}, '$')"
            return self._json_default(node, f"CAST({value} AS {target})", default)
        extractor = "json_extract" if target.startswith(("ARRAY", "MAP")) else "json_extract_scalar"
        converted = f"CAST({extractor}({source}, {path}) AS {target})"
        return self._json_default(node, converted, default)

    def _trino_json_type(self, type_name: str, node: ast.Call) -> str:
        normalized = " ".join(type_name.strip().lower().split())
        scalar_types = {
            "bool": "BOOLEAN",
            "float32": "REAL",
            "float64": "DOUBLE",
            "int8": "TINYINT",
            "int16": "SMALLINT",
            "int32": "INTEGER",
            "int64": "BIGINT",
            "string": "VARCHAR",
            "uint8": "SMALLINT",
            "uint16": "INTEGER",
            "uint32": "BIGINT",
            "uint64": "DECIMAL(20, 0)",
        }
        target = scalar_types.get(normalized)
        if target is not None:
            return target
        if normalized.startswith("nullable(") and normalized.endswith(")"):
            return self._trino_json_type(normalized[9:-1], node)
        if normalized.startswith("array(") and normalized.endswith(")"):
            return f"ARRAY({self._trino_json_type(normalized[6:-1], node)})"
        if normalized.startswith("map(") and normalized.endswith(")"):
            arguments = self._split_type_arguments(normalized[4:-1])
            if len(arguments) == 2 and arguments[0] == "string":
                return f"MAP(VARCHAR, {self._trino_json_type(arguments[1], node)})"
        self._unsupported(
            "TRINO_JSON_TARGET_TYPE_UNSUPPORTED",
            f"JSONExtract target type '{type_name}' is not supported in Trino mode.",
            node,
        )

    def _visit_json_metadata(self, node: ast.Call) -> str:
        name = node.name.lower()
        extracted: str | None
        path: str | None
        if name == "jsonextractkeysandvaluesraw":
            if not node.args:
                self._invalid_function_arguments(node, "JSONExtractKeysAndValuesRaw expects a JSON expression.")
            source = self.visit(node.args[0])
            path_args = node.args[1:]
            for key in path_args:
                if not isinstance(key, ast.Constant) or not isinstance(key.value, (str, int)):
                    self._unsupported(
                        "TRINO_JSON_DYNAMIC_PATH_UNSUPPORTED",
                        "JSONExtractKeysAndValuesRaw requires a constant key path in Trino mode.",
                        node,
                    )
            if path_args:
                extracted = self._visit_json_path(source, path_args)
                raw = f"CAST({extracted} AS MAP(VARCHAR, JSON))"
            else:
                raw = f"CAST(json_parse(CAST({source} AS VARCHAR)) AS MAP(VARCHAR, JSON))"
            entry = self._print_identifier("__hogql_json_entry")
            result = f"transform(map_entries({raw}), {entry} -> ROW({entry}[1], json_format({entry}[2])))"
            return self._json_default(node, result, "CAST(ARRAY[] AS ARRAY(ROW(VARCHAR, VARCHAR)))")
        if not node.args:
            self._invalid_function_arguments(node, f"{node.name} expects a JSON expression in Trino mode.")
        source = self.visit(node.args[0])
        path_args = node.args[1:]
        if name == "jsonhas" and any(not isinstance(key, ast.Constant) for key in path_args):
            if any(self._is_json_array_index(key) for key in path_args):
                extracted = self._visit_json_path(source, path_args)
            else:
                extracted = source
                for key in path_args:
                    if isinstance(key, ast.Constant) and isinstance(key.value, (str, int)):
                        path = self._json_path([key.value])
                    else:
                        path = self._dynamic_json_key_path(key)
                    extracted = f"json_extract({extracted}, {path})"
            return f"({extracted} IS NOT NULL)"
        path_members: list[str | int] = []
        for key in path_args:
            if not isinstance(key, ast.Constant) or not isinstance(key.value, (str, int)):
                self._unsupported(
                    "TRINO_JSON_DYNAMIC_PATH_UNSUPPORTED",
                    f"{node.name} requires a constant key path in Trino mode.",
                    node,
                )
            path_members.append(key.value)
        extracted = (
            self._visit_json_path(source, path_args)
            if any(self._is_json_array_index(key) for key in path_args)
            else None
        )
        path = None if extracted else self._json_path(path_members)
        if name == "jsonhas":
            if extracted:
                return f"({extracted} IS NOT NULL)"
            return f"(json_extract({source}, {path}) IS NOT NULL)"
        if name == "jsonlength":
            if extracted:
                return self._json_default(node, f"json_size({extracted}, '$')", "0")
            return self._json_default(node, f"json_size({source}, {path})", "0")
        raw = (
            f"CAST({extracted} AS MAP(VARCHAR, JSON))"
            if extracted
            else f"CAST(json_extract({source}, {path}) AS MAP(VARCHAR, JSON))"
        )
        return self._json_default(node, f"map_keys({raw})", "CAST(ARRAY[] AS ARRAY(VARCHAR))")

    def _visit_json_extract_keys_and_values(self, node: ast.Call) -> str:
        type_arg = node.args[-1] if len(node.args) >= 2 else None
        if not isinstance(type_arg, ast.Constant) or not isinstance(type_arg.value, str):
            self._invalid_function_arguments(
                node, "JSONExtractKeysAndValues requires a constant target type in Trino mode."
            )
        value_type = parse_keys_and_values_type(type_arg.value)
        if value_type is None:
            self._unsupported(
                "TRINO_JSON_TARGET_TYPE_UNSUPPORTED",
                f"JSONExtractKeysAndValues target type '{type_arg.value}' is not supported in Trino mode.",
                node,
            )
        path: list[str | int] = []
        for key in node.args[1:-1]:
            if (
                not isinstance(key, ast.Constant)
                or isinstance(key.value, bool)
                or not isinstance(key.value, (str, int))
            ):
                self._unsupported(
                    "TRINO_JSON_DYNAMIC_PATH_UNSUPPORTED",
                    "JSONExtractKeysAndValues requires a constant key path in Trino mode.",
                    node,
                )
            path.append(key.value)
        path_sql = escape_trino_string(keys_and_values_path(path))
        return keys_and_values(self.visit(node.args[0]), path_sql, value_type)

    def _visit_json_type(self, node: ast.Call) -> str:
        if not 1 <= len(node.args) <= 6:
            self._invalid_function_arguments(node, "JSONType expects a JSON expression and up to five path items.")
        source = self.visit(node.args[0])
        extracted = (
            f"json_parse(CAST({source} AS VARCHAR))"
            if len(node.args) == 1
            else self._visit_json_path(source, node.args[1:])
        )
        raw = f"coalesce(json_format({extracted}), 'null')"
        result = (
            "CASE WHEN __hogql_json_type = 'null' THEN 'Null' "
            "WHEN __hogql_json_type IN ('true', 'false') THEN 'Bool' "
            "WHEN starts_with(__hogql_json_type, '\"') THEN 'String' "
            "WHEN starts_with(__hogql_json_type, '[') THEN 'Array' "
            "WHEN starts_with(__hogql_json_type, '{') THEN 'Object' "
            "WHEN regexp_like(__hogql_json_type, '^-?[0-9]+$') THEN "
            "IF(starts_with(__hogql_json_type, '-') OR TRY_CAST(__hogql_json_type AS BIGINT) IS NOT NULL, "
            "'Int64', 'UInt64') ELSE 'Double' END"
        )
        return f"IF({source} IS NULL, NULL, element_at(transform(ARRAY[{raw}], __hogql_json_type -> {result}), 1))"

    def _convert_json_scalar(self, value: str, target_type: str) -> str:
        if target_type == "VARCHAR":
            converted = f"coalesce(TRY_CAST({value} AS VARCHAR), json_format({value}))"
            return f"IF(json_format({value}) = 'null', NULL, {converted})"
        converted = f"TRY_CAST({value} AS {target_type})"
        if target_type != "BOOLEAN":
            return (
                f"CASE json_format({value}) WHEN 'true' THEN CAST(1 AS {target_type}) "
                f"WHEN 'false' THEN CAST(0 AS {target_type}) ELSE {converted} END"
            )
        return converted

    def _visit_to_datetime64(self, node: ast.Call) -> str:
        if len(node.args) not in {1, 2, 3}:
            self._invalid_function_arguments(
                node, "toDateTime64 expects a value, optional precision, and optional timezone in Trino mode."
            )
        precision = 3
        if len(node.args) >= 2:
            precision_arg = node.args[1]
            if (
                not isinstance(precision_arg, ast.Constant)
                or isinstance(precision_arg.value, bool)
                or not isinstance(precision_arg.value, int)
                or not 0 <= precision_arg.value <= 12
            ):
                self._unsupported(
                    "TRINO_DATETIME_PRECISION_UNSUPPORTED",
                    "toDateTime64 requires an integer precision from 0 to 12 in Trino mode.",
                    node,
                )
            precision = precision_arg.value
        timezone = node.args[2] if len(node.args) == 3 else None
        if self._is_numeric(node.args[0]):
            return self._print_unix_timestamp(node.args[0], timezone, precision)
        timestamp = f"CAST({self.visit(node.args[0])} AS TIMESTAMP({precision}))"
        return f"with_timezone({timestamp}, {self.visit(timezone)})" if timezone is not None else timestamp

    def _print_unix_timestamp(self, seconds: ast.Expr, timezone: ast.Expr | None, precision: int | None = None) -> str:
        if precision is None:
            timestamp = f"from_unixtime(CAST({self.visit(seconds)} AS DOUBLE))"
            if timezone is not None:
                return f"at_timezone({timestamp}, {self.visit(timezone)})"
            return f"CAST({timestamp} AS TIMESTAMP)"
        nanoseconds = f"CAST(CAST({self.visit(seconds)} AS DECIMAL(38, 9)) * 1000000000 AS BIGINT)"
        timestamp = f"from_unixtime_nanos({nanoseconds})"
        if timezone is not None:
            return f"CAST(at_timezone({timestamp}, {self.visit(timezone)}) AS TIMESTAMP({precision}) WITH TIME ZONE)"
        return f"CAST({timestamp} AS TIMESTAMP({precision}))"

    def _visit_any_heavy(self, node: ast.Call) -> str:
        conditional = node.name.lower() == "anyheavyif"
        if len(node.args) != (2 if conditional else 1):
            self._invalid_function_arguments(node, f"{node.name} expects a value and, for anyHeavyIf, a condition.")
        if node.params or node.distinct or node.order_by or node.within_group:
            self._invalid_function_arguments(
                node, f"{node.name} does not support these aggregate modifiers in Trino mode."
            )
        value_type = self._resolve_type(node.args[0])
        if isinstance(value_type, (ast.IntegerType, ast.BooleanType)):
            value = f"CAST({self.visit(node.args[0])} AS BIGINT)"
        elif isinstance(value_type, ast.StringType):
            value = self.visit(node.args[0])
        else:
            self._invalid_function_arguments(node, f"{node.name} requires a string or integer value in Trino mode.")
        conditions = [node.args[1]] if conditional else []
        if node.filter_expr is not None:
            conditions.append(node.filter_expr)
        frequent = f"approx_most_frequent(1, {value}, {_ANY_HEAVY_CAPACITY})"
        if conditions:
            predicate = " AND ".join(f"({self._visit_predicate(condition)})" for condition in conditions)
            frequent = f"{frequent} FILTER (WHERE {predicate})"
        most_frequent = f"element_at(map_keys({frequent}), 1)"
        if value_type.nullable:
            return most_frequent
        default = "''" if isinstance(value_type, ast.StringType) else "BIGINT '0'"
        return f"coalesce({most_frequent}, {default})"

    def _visit_literal_transform(self, node: ast.Call) -> str:
        value, source, target = (self.visit(arg) for arg in node.args[:3])
        bound_value = f"{_TRANSFORM_SEARCH}[1]"
        bound_source = f"{_TRANSFORM_SEARCH}[2]"
        fallback = self.visit(node.args[3]) if len(node.args) == 4 else bound_value
        return (
            f"element_at(transform(ARRAY[ROW({value}, {source})], {_TRANSFORM_SEARCH} -> "
            f"CASE WHEN contains({bound_source}, {bound_value}) "
            f"THEN element_at({target}, array_position({bound_source}, {bound_value})) ELSE {fallback} END), 1)"
        )

    def _visit_multi_match_any_index(self, node: ast.Call) -> str:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, "multiMatchAnyIndex expects a haystack and an array of patterns.")
        haystack_expr, patterns = node.args
        if isinstance(patterns, ast.Array) and all(
            isinstance(pattern, ast.Constant) and isinstance(pattern.value, str) for pattern in patterns.exprs
        ):
            matches = "".join(
                f" WHEN regexp_like(__hogql_haystack, {self.visit(pattern)}) THEN {index}"
                for index, pattern in enumerate(patterns.exprs, start=1)
            )
            return (
                f"element_at(transform(ARRAY[{self.visit(haystack_expr)}], __hogql_haystack -> "
                f"CASE WHEN __hogql_haystack IS NULL THEN NULL{matches} ELSE 0 END), 1)"
            )
        search = f"ARRAY[ROW({self.visit(haystack_expr)}, {self.visit(patterns)})]"
        position = (
            "array_position(transform(__hogql_match[2], "
            "__hogql_pattern -> regexp_like(__hogql_match[1], __hogql_pattern)), TRUE)"
        )
        return f"element_at(transform({search}, __hogql_match -> IF(__hogql_match[1] IS NULL, NULL, {position})), 1)"

    def _visit_parse_datetime_best_effort(self, node: ast.Call) -> str:
        if len(node.args) not in {1, 2}:
            self._invalid_function_arguments(node, "parseDateTimeBestEffort expects a string and optional timezone.")
        value = self.visit(node.args[0])
        timezone = self.visit(node.args[1]) if len(node.args) == 2 else self._string_literal(self._get_timezone())
        day_month_year = self._string_literal("%e-%b-%y")
        # ClickHouse accepts offsets without a colon (+0000); normalize them before Trino's ISO-8601 parser.
        iso_value = f"regexp_replace({value}, '([+-][0-9]{{2}})([0-9]{{2}})$', '$1:$2')"
        parsed = (
            f"coalesce(IF(regexp_like({value}, '(Z|[+-][0-9]{{2}}:?[0-9]{{2}})$'), TRY(from_iso8601_timestamp({iso_value}))), "
            f"IF(regexp_like({value}, '^[0-9]{{9,10}}$'), from_unixtime(TRY_CAST({value} AS DOUBLE))), "
            f"with_timezone(TRY(date_parse({value}, {day_month_year})), {timezone}), "
            f"with_timezone(TRY_CAST({value} AS TIMESTAMP), {timezone}))"
        )
        return f"CAST(at_timezone({parsed}, {timezone}) AS TIMESTAMP)"

    def _visit_parse_datetime(self, node: ast.Call) -> str:
        if len(node.args) not in {2, 3}:
            self._invalid_function_arguments(
                node, "parseDateTime expects a value, format, and optional timezone in Trino mode."
            )
        format_arg = node.args[1]
        if not isinstance(format_arg, ast.Constant) or not isinstance(format_arg.value, str):
            self._unsupported(
                "TRINO_DATETIME_FORMAT_NON_CONSTANT",
                "parseDateTime requires a constant format in Trino mode.",
                node,
            )
        directives = re.findall(r"%.", format_arg.value)
        if any(directive not in _TRINO_DATE_PARSE_SPECIFIERS for directive in directives):
            self._unsupported(
                "TRINO_DATETIME_FORMAT_UNSUPPORTED",
                "parseDateTime uses a format directive that does not have matching Trino semantics.",
                node,
            )
        parsed = f"TRY(date_parse({self.visit(node.args[0])}, {self.visit(format_arg)}))"
        if len(node.args) == 3:
            return f"with_timezone({parsed}, {self.visit(node.args[2])})"
        return parsed

    def _visit_to_last_day_of_week(self, node: ast.Call) -> str:
        if len(node.args) not in {1, 2}:
            self._invalid_function_arguments(node, "toLastDayOfWeek expects a value and optional mode in Trino mode.")
        mode = 0
        if len(node.args) == 2:
            mode_arg = node.args[1]
            if (
                not isinstance(mode_arg, ast.Constant)
                or isinstance(mode_arg.value, bool)
                or not isinstance(mode_arg.value, int)
                or not 0 <= mode_arg.value <= 9
            ):
                self._unsupported(
                    "TRINO_WEEK_MODE_UNSUPPORTED",
                    "toLastDayOfWeek requires a constant ClickHouse week mode from 0 to 9 in Trino mode.",
                    node,
                )
            mode = mode_arg.value
        day_offset = 5 if mode % 2 == 0 else 6
        value = self.visit(node.args[0])
        return f"CAST(date_add('day', {day_offset}, date_trunc('week', {value})) AS DATE)"

    def _visit_date_part(self, node: ast.Call) -> str:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, "date_part expects a unit and value in Trino mode.")
        unit = node.args[0]
        if (
            not isinstance(unit, ast.Constant)
            or not isinstance(unit.value, str)
            or unit.value.lower() not in _TRINO_EXTRACT_FIELDS
        ):
            self._unsupported(
                "TRINO_DATE_PART_UNIT_UNSUPPORTED",
                "date_part requires a supported constant unit in Trino mode.",
                node,
            )
        return f"EXTRACT({unit.value.upper()} FROM {self.visit(node.args[1])})"

    def _visit_to_json_string(self, node: ast.Call) -> str:
        value = self._visit_unary_arg(node)
        return f"json_format(CAST({value} AS JSON))"

    def _visit_empty(self, node: ast.Call, *, negated: bool) -> str:
        if len(node.args) != 1:
            self._invalid_function_arguments(node, f"{node.name} expects exactly 1 argument in Trino mode.")
        arg = node.args[0]
        rendered = self.visit(arg)
        value_expr = arg
        while isinstance(value_expr, ast.Alias):
            value_expr = value_expr.expr
        arg_type = self._resolve_type(value_expr)
        if isinstance(value_expr, ast.PropertyAccess):
            arg_type = ast.StringType(nullable=True)
        conjunction = "AND" if negated else "OR"
        if isinstance(arg_type, (ast.ArrayType, ast.MapType)):
            comparison = "> 0" if negated else "= 0"
            return f"({rendered} IS {'NOT ' if negated else ''}NULL {conjunction} cardinality({rendered}) {comparison})"
        if isinstance(arg_type, ast.StringType):
            comparison = "<> ''" if negated else "= ''"
            return f"({rendered} IS {'NOT ' if negated else ''}NULL {conjunction} {rendered} {comparison})"
        self._unsupported(
            "TRINO_EMPTY_ARGUMENT_TYPE_UNSUPPORTED",
            f"{node.name} requires a string, array, or map argument in Trino mode.",
            node,
        )

    def _dynamic_json_key_path(self, key: ast.Expr) -> str:
        return f"concat('$[', json_format(CAST(CAST({self.visit(key)} AS VARCHAR) AS JSON)), ']')"

    def _is_json_array_index(self, key: ast.Expr) -> bool:
        return (isinstance(key, ast.Constant) and isinstance(key.value, int) and not isinstance(key.value, bool)) or (
            not isinstance(key, ast.Constant) and self._is_numeric(key)
        )

    def _visit_json_path(self, source: str, keys: Iterable[ast.Expr]) -> str:
        extracted = source
        is_json = False
        for key in keys:
            if self._is_json_array_index(key):
                index = str(key.value) if isinstance(key, ast.Constant) else f"CAST({self.visit(key)} AS INTEGER)"
                value = extracted if is_json else f"json_parse(CAST({extracted} AS VARCHAR))"
                extracted = f"TRY(element_at(CAST({value} AS ARRAY(JSON)), {index}))"
            else:
                path = (
                    self._json_path([key.value])
                    if isinstance(key, ast.Constant) and isinstance(key.value, str)
                    else self._dynamic_json_key_path(key)
                )
                extracted = f"json_extract({extracted}, {path})"
            is_json = True
        return extracted

    def _json_path(self, members: Iterable[str | int]) -> str:
        path = "$"
        for member in members:
            if isinstance(member, int):
                path += f"[{member}]"
            else:
                escaped = str(member).replace("\\", "\\\\").replace('"', '\\"')
                path += f'["{escaped}"]'
        # Inlined, because Trino treats every bound `?` as distinct, so a grouped JSON property
        # would never match the same property in the projection.
        return self._string_literal(path)

    def _visit_lambda_array_call(self, node: ast.Call, target: str) -> str:
        if (
            node.name.lower() == "arraymap"
            and len(node.args) == 3
            and isinstance(node.args[0], ast.Lambda)
            and len(node.args[0].args) == 2
        ):
            left = self.visit(node.args[1])
            right = self.visit(node.args[2])
            mapped = f"zip_with({left}, {right}, {self.visit(node.args[0])})"
            return (
                f"IF(cardinality({left}) = cardinality({right}), {mapped}, "
                "fail('arrayMap requires equal-length arrays'))"
            )
        predicate = target in {"filter", "any_match", "all_match"}
        lambda_node = node.args[0] if node.args else None
        if predicate and len(node.args) == 3 and isinstance(lambda_node, ast.Lambda) and len(lambda_node.args) == 2:
            return self._visit_zipped_predicate_call(node, lambda_node, target)
        if len(node.args) != 2 or not isinstance(lambda_node, ast.Lambda):
            self._invalid_function_arguments(node, f"{node.name} expects a lambda and array in Trino mode.")
        rendered_lambda = self._visit_predicate_lambda(lambda_node) if predicate else self.visit(lambda_node)
        return f"{target}({self.visit(node.args[1])}, {rendered_lambda})"

    def _visit_predicate_lambda(self, node: ast.Lambda) -> str:
        # ClickHouse treats any non-zero lambda result as true, while Trino's filter needs a boolean.
        identifiers = [self._print_identifier(arg) for arg in node.args]
        arguments = identifiers[0] if len(identifiers) == 1 else f"({', '.join(identifiers)})"
        return f"{arguments} -> {self._visit_predicate(self._lambda_body(node))}"

    def _visit_zipped_predicate_call(self, node: ast.Call, lambda_node: ast.Lambda, target: str) -> str:
        left = self.visit(node.args[1])
        right = self.visit(node.args[2])
        if target == "filter":
            # Keep each left item with its verdict, because the lambda sees the item pair but returns the left item.
            first = self._print_identifier(lambda_node.args[0])
            rows = f"zip_with({left}, {right}, {self._visit_zip_row_lambda(lambda_node, first)})"
            result = f"transform(filter({rows}, __hogql_row -> __hogql_row[2]), __hogql_row -> __hogql_row[1])"
        else:
            verdicts = f"zip_with({left}, {right}, {self._visit_predicate_lambda(lambda_node)})"
            result = f"{target}({verdicts}, __hogql_verdict -> __hogql_verdict)"
        return (
            f"IF(cardinality({left}) = cardinality({right}), {result}, "
            f"fail('{node.name} requires equal-length arrays'))"
        )

    def _visit_zip_row_lambda(self, node: ast.Lambda, first: str) -> str:
        identifiers = [self._print_identifier(arg) for arg in node.args]
        return f"({', '.join(identifiers)}) -> ROW({first}, {self._visit_predicate(self._lambda_body(node))})"

    def _lambda_body(self, node: ast.Lambda) -> ast.Expr:
        if isinstance(node.expr, ast.Block):
            self._unsupported("TRINO_LAMBDA_BLOCK_UNSUPPORTED", "Lambda blocks are not supported in Trino mode.", node)
        return node.expr

    def _visit_array_sort_key(self, node: ast.Call) -> str:
        key = node.args[0]
        if not isinstance(key, ast.Lambda) or len(key.args) != 1:
            self._invalid_function_arguments(node, "arraySort expects a single-argument key lambda and array.")
        arg = self._print_identifier(key.args[0])
        keyed = f"transform({self.visit(node.args[1])}, {arg} -> ROW({self.visit(key.expr)}, {arg}))"
        return (
            f"transform(array_sort({keyed}, (__hogql_left, __hogql_right) -> "
            "CASE WHEN __hogql_left[1] IS NULL AND __hogql_right[1] IS NULL THEN 0 "
            "WHEN __hogql_left[1] IS NULL THEN 1 WHEN __hogql_right[1] IS NULL THEN -1 "
            "WHEN __hogql_left[1] < __hogql_right[1] THEN -1 "
            "WHEN __hogql_left[1] > __hogql_right[1] THEN 1 ELSE 0 END), __hogql_pair -> __hogql_pair[2])"
        )

    def _visit_array_auc(self, node: ast.Call) -> str:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, "arrayAUC expects score and label arrays in Trino mode.")
        score_type = self._resolve_type(node.args[0])
        label_type = self._resolve_type(node.args[1])
        if (
            not isinstance(score_type, ast.ArrayType)
            or not isinstance(score_type.item_type, (ast.IntegerType, ast.FloatType))
            or score_type.item_type.nullable
            or not isinstance(label_type, ast.ArrayType)
            or not isinstance(label_type.item_type, (ast.IntegerType, ast.FloatType))
            or label_type.item_type.nullable
        ):
            self._invalid_function_arguments(node, "arrayAUC requires non-null numeric score and label items.")
        scores = self.visit(node.args[0])
        labels = self.visit(node.args[1])
        pairs = (
            "zip(transform(__hogql_auc_arrays[1], __hogql_score -> CAST(__hogql_score AS DOUBLE)), "
            "transform(__hogql_auc_arrays[2], __hogql_label -> __hogql_label <> 0))"
        )
        ordered = (
            f"array_sort({pairs}, (__hogql_left, __hogql_right) -> CASE "
            "WHEN is_nan(__hogql_left[1]) AND is_nan(__hogql_right[1]) THEN 0 "
            "WHEN is_nan(__hogql_left[1]) THEN 1 WHEN is_nan(__hogql_right[1]) THEN -1 "
            "WHEN __hogql_left[1] < __hogql_right[1] THEN -1 "
            "WHEN __hogql_left[1] > __hogql_right[1] THEN 1 ELSE 0 END)"
        )
        state_type = (
            "ROW(seen BOOLEAN, score DOUBLE, group_positive BIGINT, group_negative BIGINT, "
            "negative_before BIGINT, positive_total BIGINT, negative_total BIGINT, favorable DOUBLE)"
        )
        positive = "IF(__hogql_pair[2], BIGINT '1', BIGINT '0')"
        negative = "IF(__hogql_pair[2], BIGINT '0', BIGINT '1')"
        same_score = "(is_nan(__hogql_state[2]) AND is_nan(__hogql_pair[1])) OR __hogql_state[2] = __hogql_pair[1]"
        initial = f"CAST(ROW(false, 0e0, 0, 0, 0, 0, 0, 0e0) AS {state_type})"
        first = (
            f"CAST(ROW(true, __hogql_pair[1], {positive}, {negative}, 0, {positive}, {negative}, 0e0) AS {state_type})"
        )
        tied = (
            f"CAST(ROW(true, __hogql_state[2], __hogql_state[3] + {positive}, "
            f"__hogql_state[4] + {negative}, __hogql_state[5], __hogql_state[6] + {positive}, "
            f"__hogql_state[7] + {negative}, __hogql_state[8]) AS {state_type})"
        )
        next_score = (
            f"CAST(ROW(true, __hogql_pair[1], {positive}, {negative}, "
            f"__hogql_state[5] + __hogql_state[4], __hogql_state[6] + {positive}, "
            f"__hogql_state[7] + {negative}, __hogql_state[8] + __hogql_state[3] * "
            f"(__hogql_state[5] + __hogql_state[4] / 2e0)) AS {state_type})"
        )
        scan = (
            f"reduce({ordered}, {initial}, (__hogql_state, __hogql_pair) -> "
            f"IF(NOT __hogql_state[1], {first}, IF({same_score}, {tied}, {next_score})), "
            "__hogql_state -> __hogql_state)"
        )
        favorable = "__hogql_state[8] + __hogql_state[3] * (__hogql_state[5] + __hogql_state[4] / 2e0)"
        result = (
            "IF(__hogql_state[6] = 0 OR __hogql_state[7] = 0, nan(), "
            f"({favorable}) / (__hogql_state[6] * __hogql_state[7]))"
        )
        result = f"element_at(transform(ARRAY[{scan}], __hogql_state -> {result}), 1)"
        result = (
            "IF(cardinality(__hogql_auc_arrays[1]) = cardinality(__hogql_auc_arrays[2]), "
            f"{result}, fail('arrayAUC requires equal-length arrays'))"
        )
        return (
            f"element_at(transform(ARRAY[ROW({scores}, {labels})], __hogql_auc_arrays -> "
            f"IF(__hogql_auc_arrays[1] IS NULL OR __hogql_auc_arrays[2] IS NULL, NULL, {result})), 1)"
        )

    def _visit_start_of_interval(self, node: ast.Call) -> str:
        if len(node.args) not in {2, 3} or not isinstance(node.args[1], ast.Call):
            self._invalid_function_arguments(node, "toStartOfInterval expects a timestamp and constant interval.")
        interval = node.args[1]
        fixed_units = {
            "tointervalsecond": 1,
            "tointervalminute": 60,
            "tointervalhour": 60 * 60,
            "tointervalday": 24 * 60 * 60,
            "tointervalweek": 7 * 24 * 60 * 60,
        }
        calendar_units = {"tointervalmonth": 1, "tointervalquarter": 3, "tointervalyear": 12}
        normalized_unit = interval.name.lower()
        unit = fixed_units.get(normalized_unit) or calendar_units.get(normalized_unit)
        if (
            unit is None
            or len(interval.args) != 1
            or not isinstance(interval.args[0], ast.Constant)
            or not isinstance(interval.args[0].value, int)
            or interval.args[0].value <= 0
        ):
            self._unsupported(
                "TRINO_INTERVAL_BUCKET_UNSUPPORTED",
                "toStartOfInterval requires a positive constant whole-unit interval in Trino mode.",
                node,
            )
        width = unit * interval.args[0].value
        value = self.visit(node.args[0])
        if len(node.args) == 3:
            origin = self.visit(node.args[2])
        elif normalized_unit == "tointervalhour":
            origin = f"date_trunc('day', {value})"
        else:
            origins = {
                "tointervalsecond": "TIMESTAMP '1970-01-01 00:00:00'",
                "tointervalminute": "TIMESTAMP '1970-01-01 00:00:00'",
                "tointervalday": "TIMESTAMP '1970-01-01 00:00:00'",
                "tointervalweek": "TIMESTAMP '1970-01-05 00:00:00'",
                "tointervalmonth": "TIMESTAMP '1900-01-01 00:00:00'",
                "tointervalquarter": "TIMESTAMP '1900-01-01 00:00:00'",
                "tointervalyear": "TIMESTAMP '0000-01-01 00:00:00'",
            }
            origin = origins[normalized_unit]
        if normalized_unit in calendar_units:
            bucket = (
                f"date_add('month', CAST(floor(date_diff('month', {origin}, {value}) / {width}e0) AS BIGINT) * "
                f"{width}, {origin})"
            )
            return f"CAST({bucket} AS DATE)"
        return (
            f"date_add('second', CAST(floor(date_diff('second', {origin}, {value}) / {width}e0) AS BIGINT) * "
            f"{width}, {origin})"
        )

    def _visit_date_bin(self, node: ast.Call) -> str:
        if len(node.args) != 3 or not isinstance(node.args[0], ast.Call):
            self._invalid_function_arguments(node, "date_bin expects a constant interval, timestamp, and origin.")
        interval = node.args[0]
        fixed_units = {
            "tointervalsecond": 1,
            "tointervalminute": 60,
            "tointervalhour": 60 * 60,
            "tointervalday": 24 * 60 * 60,
            "tointervalweek": 7 * 24 * 60 * 60,
        }
        calendar_units = {"tointervalmonth": 1, "tointervalquarter": 3, "tointervalyear": 12}
        normalized_unit = interval.name.lower()
        unit = fixed_units.get(normalized_unit) or calendar_units.get(normalized_unit)
        if (
            unit is None
            or len(interval.args) != 1
            or not isinstance(interval.args[0], ast.Constant)
            or not isinstance(interval.args[0].value, int)
            or interval.args[0].value <= 0
        ):
            self._unsupported(
                "TRINO_INTERVAL_BUCKET_UNSUPPORTED",
                "date_bin requires a positive constant whole-unit interval in Trino mode.",
                node,
            )
        width = unit * interval.args[0].value
        source = self.visit(node.args[1])
        origin = self.visit(node.args[2])
        date_part = "month" if normalized_unit in calendar_units else "second"
        bucket = f"date_add('{date_part}', CAST(floor(date_diff('{date_part}', __hogql_date_bin[2], __hogql_date_bin[1]) / {width}e0) AS BIGINT) * {width}, __hogql_date_bin[2])"
        bucket = (
            "IF(__hogql_date_bin[1] < __hogql_date_bin[2], "
            f"fail('date_bin origin must not be after timestamp'), {bucket})"
        )
        return f"element_at(transform(ARRAY[ROW({source}, {origin})], __hogql_date_bin -> {bucket}), 1)"

    def _visit_unary_function(self, node: ast.Call, target: str) -> str:
        return f"{target}({self._visit_unary_arg(node)})"

    def _visit_mapped_array_arg(self, node: ast.Call) -> str:
        # ClickHouse's `f(lambda, arr)` form is `f(arrayMap(lambda, arr))`.
        if len(node.args) == 2 and isinstance(node.args[0], ast.Lambda):
            return self._visit_lambda_array_call(node, "transform")
        return self._visit_unary_arg(node)

    def _visit_unary_arg(self, node: ast.Call) -> str:
        if len(node.args) != 1:
            self._invalid_function_arguments(node, f"{node.name} expects exactly 1 argument in Trino mode.")
        return self.visit(node.args[0])

    def _visit_split(self, node: ast.Call) -> str:
        separator, value = node.args[0], node.args[1]
        if _splits_into_characters(node.name, separator):
            return f"regexp_extract_all({self.visit(value)}, '(?s).')"
        rendered_separator = self.visit(separator)
        return f"split({self.visit(value)}, {rendered_separator})"

    def _visit_binary_args(self, node: ast.Call) -> _BinaryArguments:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, f"{node.name} expects exactly 2 arguments in Trino mode.")
        return _BinaryArguments(left=self.visit(node.args[0]), right=self.visit(node.args[1]))

    def _visit_binary_function(self, node: ast.Call, target: str) -> str:
        binary_args = self._visit_binary_args(node)
        return f"{target}({binary_args.left}, {binary_args.right})"

    def _visit_variadic_function(self, node: ast.Call, target: str, minimum: int) -> str:
        if len(node.args) < minimum:
            self._invalid_function_arguments(node, f"{node.name} expects at least {minimum} arguments in Trino mode.")
        return f"{target}({', '.join(self.visit(arg) for arg in node.args)})"

    def _visit_range(self, node: ast.Call) -> str:
        if len(node.args) == 1:
            start = "0"
            end = self.visit(node.args[0])
        elif len(node.args) in {2, 3}:
            start = self.visit(node.args[0])
            end = self.visit(node.args[1])
        else:
            self._invalid_function_arguments(node, "range expects one to three arguments in Trino mode.")
        step = 1
        if len(node.args) == 3:
            step_arg = node.args[2]
            # A constant positive step keeps the Trino sequence ascending, as the exclusive end filter assumes.
            if (
                not isinstance(step_arg, ast.Constant)
                or isinstance(step_arg.value, bool)
                or not isinstance(step_arg.value, int)
                or step_arg.value <= 0
            ):
                self._unsupported(
                    "TRINO_RANGE_STEP_UNSUPPORTED",
                    "range requires a constant positive integer step in Trino mode.",
                    node,
                )
            step = step_arg.value
        value = self._print_identifier("__hogql_range_value")
        if all(isinstance(arg, ast.Constant) for arg in node.args):
            values = bounded_sequence(start, f"greatest(({end}) - 1, {start})", step)
            return f"filter({values}, {value} -> ({value} < {end}))"
        values = bounded_sequence("__hogql_range[1]", "greatest(__hogql_range[2] - 1, __hogql_range[1])", step)
        return (
            f"element_at(transform(ARRAY[ROW({start}, {end})], __hogql_range -> "
            f"filter({values}, {value} -> ({value} < __hogql_range[2]))), 1)"
        )

    def _visit_map_from_arrays(self, node: ast.Call) -> str:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, "mapFromArrays expects key and value arrays in Trino mode.")
        key_expression = node.args[0]
        if isinstance(key_expression, ast.Array) and all(
            isinstance(key, ast.Constant) and key.value is not None for key in key_expression.exprs
        ):
            key_values = [key.value for key in key_expression.exprs if isinstance(key, ast.Constant)]
            if any(value in key_values[:index] for index, value in enumerate(key_values)):
                self._unsupported(
                    "TRINO_MAP_DUPLICATE_KEYS_UNSUPPORTED",
                    "ClickHouse maps with duplicate keys cannot be represented safely in Trino.",
                    node,
                )
            return self._visit_binary_function(node, "map")
        keys = self.visit(node.args[0])
        values = self.visit(node.args[1])
        return (
            f"element_at(transform(ARRAY[ROW({keys}, {values})], __hogql_args -> "
            "IF(cardinality(__hogql_args[1]) = cardinality(__hogql_args[2]) "
            "AND all_match(__hogql_args[1], __hogql_key -> __hogql_key IS NOT NULL) "
            "AND cardinality(array_distinct(__hogql_args[1])) = cardinality(__hogql_args[1]), "
            "map(__hogql_args[1], __hogql_args[2]), "
            "fail('mapFromArrays requires equal-length arrays with unique, non-null keys'))), 1)"
        )

    def _visit_map_populate_series(self, node: ast.Call) -> str:
        if len(node.args) not in {1, 2}:
            self._invalid_function_arguments(node, "mapPopulateSeries supports a map and optional maximum key.")
        map_type = self._resolve_type(node.args[0])
        if not isinstance(map_type, ast.MapType) or not isinstance(map_type.key_type, ast.IntegerType):
            self._invalid_function_arguments(node, "mapPopulateSeries requires a resolved integer-keyed map type.")
        source = self.visit(node.args[0])
        upper = self.visit(node.args[1]) if len(node.args) == 2 else "array_max(map_keys(__hogql_series_map))"
        default = self._default_value(map_type.value_type, node)
        keys = (
            f"filter(sequence(array_min(map_keys(__hogql_series_map)), "
            f"greatest(array_min(map_keys(__hogql_series_map)), {upper})), __hogql_key -> __hogql_key <= {upper})"
        )
        entries = (
            f"transform({keys}, __hogql_key -> ROW(__hogql_key, "
            f"IF(contains(map_keys(__hogql_series_map), __hogql_key), "
            f"element_at(__hogql_series_map, __hogql_key), {default})))"
        )
        result = f"IF(cardinality(__hogql_series_map) = 0, __hogql_series_map, map_from_entries({entries}))"
        return f"element_at(transform(ARRAY[{source}], __hogql_series_map -> {result}), 1)"

    def _tuple_arithmetic_type(self, node: ast.Call) -> ast.TupleType:
        name = node.name.lower()
        if len(node.args) != (1 if name == "tuplenegate" else 2):
            self._invalid_function_arguments(node, f"{node.name} has an unsupported argument count in Trino mode.")
        left_type = self._resolve_type(node.args[0])
        if not isinstance(left_type, ast.TupleType) or left_type.repeat or not left_type.item_types:
            self._invalid_function_arguments(node, f"{node.name} requires a tuple with known items in Trino mode.")
        right_type = self._resolve_type(node.args[1]) if len(node.args) == 2 else None
        right_items: list[ast.ConstantType | None]
        if name.endswith("bynumber"):
            right_items = [right_type] * len(left_type.item_types)
        elif name == "tuplenegate":
            right_items = list(left_type.item_types)
        else:
            if (
                not isinstance(right_type, ast.TupleType)
                or right_type.repeat
                or len(left_type.item_types) != len(right_type.item_types)
            ):
                self._invalid_function_arguments(node, f"{node.name} requires equal tuple sizes in Trino mode.")
            right_items = list(right_type.item_types)
        result_types: list[ast.ConstantType] = []
        for left_item, right_item in zip(left_type.item_types, right_items):
            if name != "tuplehammingdistance" and not all(
                isinstance(item, (ast.IntegerType, ast.FloatType)) for item in (left_item, right_item)
            ):
                self._invalid_function_arguments(node, f"{node.name} requires integer or float items in Trino mode.")
            nullable = left_item.nullable or (right_item is not None and right_item.nullable)
            result_types.append(
                ast.FloatType(nullable=nullable)
                if "divide" in name or any(isinstance(item, ast.FloatType) for item in (left_item, right_item))
                else ast.IntegerType(nullable=nullable)
            )
        return ast.TupleType(item_types=result_types)

    def _visit_tuple_arithmetic(self, node: ast.Call) -> str:
        name = node.name.lower()
        result_type = self._tuple_arithmetic_type(node)
        operator = TRINO_TUPLE_OPERATORS[name]
        items = []
        for index in range(1, len(result_type.item_types) + 1):
            left = f"__hogql_tuple_args[1][{index}]"
            right = f"__hogql_tuple_args[2][{index}]"
            if name.endswith("bynumber"):
                right = "__hogql_tuple_args[2]"
            if name == "tuplenegate":
                items.append(f"(-{left})")
            elif name == "tuplehammingdistance":
                items.append(f"CAST({left} != {right} AS BIGINT)")
            else:
                if operator == "/":
                    left = f"CAST({left} AS DOUBLE)"
                items.append(f"({left} {operator} {right})")
        result = f"({' + '.join(items)})" if name == "tuplehammingdistance" else f"ROW({', '.join(items)})"
        args = ", ".join(self.visit(arg) for arg in node.args)
        return f"element_at(transform(ARRAY[ROW({args})], __hogql_tuple_args -> {result}), 1)"

    def _default_value(self, value_type: ast.ConstantType | None, node: ast.Call) -> str:
        if isinstance(value_type, ast.UnknownType):
            self._unsupported(
                "TRINO_DEFAULT_VALUE_TYPE_UNSUPPORTED", f"{node.name} requires a known result type in Trino mode.", node
            )
        if value_type is not None and value_type.nullable:
            return "NULL"
        if isinstance(value_type, ast.StringType):
            return "''"
        if isinstance(value_type, (ast.IntegerType, ast.DecimalType)):
            return "0"
        if isinstance(value_type, ast.FloatType):
            return "DOUBLE '0'"
        if isinstance(value_type, ast.BooleanType):
            return "FALSE"
        if isinstance(value_type, ast.DateType):
            return "DATE '1970-01-01'"
        if isinstance(value_type, ast.DateTimeType):
            return "TIMESTAMP '1970-01-01 00:00:00'"
        if isinstance(value_type, ast.ArrayType):
            return "ARRAY[]"
        if isinstance(value_type, ast.TupleType):
            return f"ROW({', '.join(self._default_value(item, node) for item in value_type.item_types)})"
        self._unsupported(
            "TRINO_DEFAULT_VALUE_TYPE_UNSUPPORTED", f"{node.name} requires a supported result type in Trino mode.", node
        )

    def _visit_vector_rewrite(self, node: ast.Call) -> str:
        name = node.name.lower()
        normalized = name.endswith("normalize")
        distance = name == "lpdistance"
        parameterized = name.startswith("lp")
        expected_args = 1 + int(distance) + int(parameterized)
        if len(node.args) != expected_args:
            self._invalid_function_arguments(node, f"{node.name} has an unsupported argument count in Trino mode.")
        vectors = []
        first_type = self._resolve_type(node.args[0])
        for source in node.args[: 2 if distance else 1]:
            value_type = self._resolve_type(source)
            if isinstance(value_type, ast.ArrayType) and not normalized:
                item_types = [value_type.item_type]
                vector = f"transform({self.visit(source)}, __hogql_item -> CAST(__hogql_item AS DOUBLE))"
            elif isinstance(value_type, ast.TupleType) and value_type.item_types and not value_type.repeat:
                item_types = value_type.item_types
                items = ", ".join(f"CAST(__hogql_tuple[{index}] AS DOUBLE)" for index in range(1, len(item_types) + 1))
                vector = f"element_at(transform(ARRAY[{self.visit(source)}], __hogql_tuple -> ARRAY[{items}]), 1)"
            else:
                self._invalid_function_arguments(
                    node, f"{node.name} requires a supported numeric vector in Trino mode."
                )
            if any(not isinstance(item, (ast.IntegerType, ast.FloatType)) or item.nullable for item in item_types):
                self._invalid_function_arguments(
                    node, f"{node.name} requires non-null integer or float items in Trino mode."
                )
            vectors.append(vector)
        if distance and type(first_type) is not type(self._resolve_type(node.args[1])):
            self._invalid_function_arguments(node, "LpDistance requires two arrays or two tuples in Trino mode.")
        parameter = self.visit(node.args[-1]) if parameterized else ("2" if name == "l2normalize" else "1")
        values = "__hogql_vectors[1]"
        if distance:
            values = "zip_with(__hogql_vectors[1], __hogql_vectors[2], (__hogql_left, __hogql_right) -> __hogql_left - __hogql_right)"
        exponent = f"CAST(__hogql_vectors[{len(vectors) + 1}] AS DOUBLE)"
        if name == "linfnormalize":
            norm = f"coalesce(array_max(transform({values}, __hogql_item -> abs(__hogql_item))), DOUBLE '0')"
        else:
            norm = f"power(reduce({values}, DOUBLE '0', (__hogql_total, __hogql_item) -> __hogql_total + power(abs(__hogql_item), {exponent}), __hogql_total -> __hogql_total), 1e0 / {exponent})"
        result = norm
        if normalized:
            assert isinstance(first_type, ast.TupleType)
            items = ", ".join(
                f"element_at(__hogql_vectors[1], {index}) / __hogql_norm"
                for index in range(1, len(first_type.item_types) + 1)
            )
            result = f"element_at(transform(ARRAY[{norm}], __hogql_norm -> ROW({items})), 1)"
        if parameterized:
            result = f"IF(is_nan({exponent}) OR ({exponent} >= 1 AND NOT is_infinite({exponent})), {result}, fail('Lp exponent must be at least one and not infinite'))"
        if distance:
            result = f"IF(cardinality(__hogql_vectors[1]) = cardinality(__hogql_vectors[2]), {result}, fail('LpDistance requires equal vector lengths'))"
        return f"element_at(transform(ARRAY[ROW({', '.join([*vectors, parameter])})], __hogql_vectors -> {result}), 1)"

    def _visit_array_reduce(self, node: ast.Call) -> str:
        if len(node.args) < 2 or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
            self._invalid_function_arguments(node, "arrayReduce requires a constant aggregate name in Trino mode.")
        aggregate_name = node.args[0].value
        aggregates = {
            f"{base}{suffix}": (base, suffix)
            for base in ("sum", "avg", "min", "max", "count")
            for suffix in ("", "Map")
        }
        if aggregate_name not in aggregates or len(node.args) != 2:
            self._invalid_function_arguments(node, "arrayReduce does not support this aggregate form in Trino mode.")
        array_type = self._resolve_type(node.args[1])
        if not isinstance(array_type, ast.ArrayType):
            self._invalid_function_arguments(node, "arrayReduce requires a resolved array type in Trino mode.")
        values = self.visit(node.args[1])
        base, mode = aggregates[aggregate_name]
        if mode:
            return self._container_aggregate(node, base, mode, values, array_type.item_type)
        return self._array_aggregate(node, base, values, array_type.item_type)

    def _visit_array_scan(self, node: ast.Call) -> str:
        name = node.name.lower()
        fill = name in {"arrayfill", "arrayreversefill"}
        split = name in {"arraysplit", "arrayreversesplit"}
        has_lambda = bool(node.args) and isinstance(node.args[0], ast.Lambda)
        if len(node.args) != (2 if has_lambda else 1) or ((fill or split) and not has_lambda):
            self._invalid_function_arguments(
                node, f"{node.name} requires one array and an optional single-argument lambda in Trino mode."
            )
        array = node.args[-1]
        array_type = self._resolve_type(array)
        if not isinstance(array_type, ast.ArrayType):
            self._invalid_function_arguments(node, f"{node.name} requires a resolved array type in Trino mode.")
        if has_lambda:
            predicate = node.args[0]
            assert isinstance(predicate, ast.Lambda)
            if len(predicate.args) != 1 or not isinstance(predicate.expr, ast.Expr):
                self._invalid_function_arguments(node, f"{node.name} requires a single-argument lambda in Trino mode.")
            mapped = f"transform(__hogql_scan_array, {self.visit(predicate)})"
            item_type = self._resolve_type(predicate.expr)
        else:
            mapped = "__hogql_scan_array"
            item_type = array_type.item_type
        if split:
            size = "cardinality(__hogql_scan_array)"
            condition_index = "__hogql_position - 1" if name == "arrayreversesplit" else "__hogql_position"
            positions = f"filter({array_indexes('__hogql_scan_array')}, __hogql_position -> IF(__hogql_position > 1, CAST(element_at(__hogql_flags, {condition_index}) AS BOOLEAN), FALSE))"
            boundaries = f"concat(ARRAY[1], {positions}, ARRAY[{size} + 1])"
            segments = bounded_sequence("1", "cardinality(__hogql_boundaries) - 1")
            result = (
                f"element_at(transform(ARRAY[{boundaries}], __hogql_boundaries -> "
                f"transform({segments}, __hogql_segment -> "
                "slice(__hogql_scan_array, __hogql_boundaries[__hogql_segment], "
                "__hogql_boundaries[__hogql_segment + 1] - __hogql_boundaries[__hogql_segment]))), 1)"
            )
            result = f"IF({size} = 0, ARRAY[], element_at(transform(ARRAY[{mapped}], __hogql_flags -> {result}), 1))"
        elif fill:
            pairs = f"zip(__hogql_scan_array, {mapped})"
            if name == "arrayreversefill":
                pairs = f"reverse({pairs})"
            item = "IF(cardinality(__hogql_filled) = 0 OR CAST(__hogql_pair[2] AS BOOLEAN), __hogql_pair[1], element_at(__hogql_filled, -1))"
            result = f"reduce({pairs}, slice(__hogql_scan_array, 1, 0), (__hogql_filled, __hogql_pair) -> concat(__hogql_filled, ARRAY[{item}], slice(__hogql_scan_array, 1, 0)), __hogql_filled -> __hogql_filled)"
            if name == "arrayreversefill":
                result = f"reverse({result})"
        else:
            if not isinstance(item_type, (ast.IntegerType, ast.FloatType)) or item_type.nullable:
                self._invalid_function_arguments(
                    node, f"{node.name} requires non-null integer or float items in Trino mode."
                )
            numeric_type = "DOUBLE" if isinstance(item_type, ast.FloatType) else "BIGINT"
            total = "__hogql_scan_state[1] + __hogql_item"
            if name == "arraycumsumnonnegative":
                total = f"greatest({total}, 0)"
            initial = f"CAST(ROW(0, ARRAY[]) AS ROW(total {numeric_type}, items ARRAY({numeric_type})))"
            result = f"reduce({mapped}, {initial}, (__hogql_scan_state, __hogql_item) -> ROW({total}, concat(__hogql_scan_state[2], ARRAY[{total}])), __hogql_scan_state -> __hogql_scan_state[2])"
        return f"element_at(transform(ARRAY[{self.visit(array)}], __hogql_scan_array -> {result}), 1)"

    def _argument_aggregate(
        self,
        node: ast.Call,
        base: str,
        mode: str,
        empty: str,
        args: list[ast.Expr],
        aggregate_filter: str,
        window_predicate: str,
    ) -> str:
        if len(args) != 2 and not (base == "count" and len(args) == 1):
            self._invalid_function_arguments(node, f"{node.name} requires a value and a selection key in Trino mode.")
        key_type = self._resolve_type(args[-1])
        if not isinstance(
            key_type,
            (ast.IntegerType, ast.FloatType, ast.StringType, ast.DateType, ast.DateTimeType, ast.BooleanType),
        ):
            self._invalid_function_arguments(
                node, f"{node.name} requires a supported scalar selection key in Trino mode."
            )
        value_type = self._resolve_type(args[0]) if len(args) == 2 else ast.IntegerType()
        if value_type is None:
            self._invalid_function_arguments(node, f"{node.name} requires a resolved value type in Trino mode.")
        item_type = replace(value_type, nullable=value_type.nullable or key_type.nullable)
        value = self.visit(args[0]) if len(args) == 2 else "1"
        row = f"ROW({value}, {self.visit(args[-1])})"
        if window_predicate:
            row = f"IF({window_predicate}, {row}, NULL)"
        rows = f"coalesce(array_agg({row}){aggregate_filter}, ARRAY[])"
        valid_rows = "filter(__hogql_arg_rows, __hogql_arg_row -> __hogql_arg_row[2] IS NOT NULL)"
        values = "filter(__hogql_key_rows, __hogql_arg_row -> __hogql_arg_row[1] IS NOT NULL)"
        direction = "min" if mode == "ArgMin" else "max"
        extreme = f"array_{direction}(transform(__hogql_value_rows, __hogql_arg_row -> __hogql_arg_row[2]))"
        selected = "transform(filter(__hogql_value_rows, __hogql_arg_row -> __hogql_arg_row[2] = __hogql_extreme), __hogql_arg_row -> __hogql_arg_row[1])"
        result = self._array_aggregate(node, base, selected, item_type)
        if empty:
            default = (
                "NULL"
                if empty == "OrNull"
                else ("0" if base in {"count", "countDistinct"} else self._default_value(item_type, node))
            )
            result = f"IF(cardinality(__hogql_value_rows) = 0, {default}, {result})"
        result = f"element_at(transform(ARRAY[{extreme}], __hogql_extreme -> {result}), 1)"
        result = f"element_at(transform(ARRAY[{values}], __hogql_value_rows -> {result}), 1)"
        result = f"element_at(transform(ARRAY[{valid_rows}], __hogql_key_rows -> {result}), 1)"
        if isinstance(key_type, ast.FloatType):
            result = f"IF(any_match(__hogql_arg_rows, __hogql_arg_row -> coalesce(is_nan(__hogql_arg_row[2]), false)), fail('NaN selection keys are not supported'), {result})"
        if base in {"min", "max"} and isinstance(value_type, ast.FloatType):
            result = f"IF(any_match(__hogql_arg_rows, __hogql_arg_row -> coalesce(is_nan(__hogql_arg_row[1]), false)), fail('NaN argument-selection values are not supported'), {result})"
        return f"element_at(transform(ARRAY[{rows}], __hogql_arg_rows -> {result}), 1)"

    def _visit_filtered_aggregate(self, node: ast.Call, name: str) -> str | None:
        if node.filter_expr is None:
            return None
        if name in _TRINO_NATIVE_FILTER_AGGREGATES:
            unfiltered = clone_expr(node, clear_types=False)
            unfiltered.filter_expr = None
            return f"{self.visit_call(unfiltered)} FILTER (WHERE {self._visit_predicate(node.filter_expr)})"
        if name in _TRINO_FILTER_AWARE_AGGREGATES or find_hogql_aggregation(node.name) is None:
            return None
        return self.visit_call(self._filter_as_if_combinator(node, node.filter_expr))

    def _filter_as_if_combinator(self, node: ast.Call, filter_expr: ast.Expr) -> ast.Call:
        conditional = node.name.lower().endswith("if")
        if_name = node.name if conditional else f"{node.name}If"
        if (
            (conditional and not node.args)
            or node.distinct
            or node.order_by
            or node.within_group is not None
            or find_hogql_aggregation(if_name) is None
            or if_name.lower() not in TRINO_SUPPORTED_CALLS
        ):
            self._unsupported(
                "TRINO_AGGREGATE_FILTER_UNSUPPORTED",
                f"{node.name} does not support this FILTER clause in Trino mode.",
                node,
            )
        folded = clone_expr(node, clear_types=False)
        values = folded.args[:-1] if conditional else folded.args
        conditions = folded.args[-1:] if conditional else []
        folded.name = if_name
        folded.filter_expr = None
        folded.args = [*values, ast.And(exprs=[*conditions, filter_expr])]
        return folded

    def _visit_aggregate_combinator(self, node: ast.Call, *, over: str = "") -> str:
        base, array, empty, conditional = TRINO_AGGREGATE_COMBINATORS[node.name.lower()]
        if node.params or node.distinct or node.order_by or node.within_group:
            self._invalid_function_arguments(
                node, f"{node.name} does not support these aggregate modifiers in Trino mode."
            )
        args = node.args[:-1] if conditional else node.args
        predicates = []
        if conditional:
            predicates.append(self._visit_predicate(node.args[-1]))
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        predicate_sql = " AND ".join(f"({predicate})" for predicate in predicates)
        window_predicate = predicate_sql if over else ""
        aggregate_filter = f" FILTER (WHERE {predicate_sql})" if predicates and not over else ""
        aggregate_filter += over
        if array in {"ArgMin", "ArgMax"}:
            return self._argument_aggregate(node, base, array, empty, args, aggregate_filter, window_predicate)
        if len(args) != 1 and not (base == "count" and not array and not args):
            self._invalid_function_arguments(node, f"{node.name} requires one value argument in Trino mode.")
        value = self.visit(args[0]) if args else "*"
        value_type = self._resolve_type(args[0]) if args else ast.IntegerType()
        if value_type is None:
            self._invalid_function_arguments(node, f"{node.name} requires a resolved value type in Trino mode.")
        if window_predicate:
            value = f"IF({window_predicate}, {value if args else '1'}, NULL)"
        count = f"count({value}){aggregate_filter}"
        if not array:
            if base == "median":
                rows = f"coalesce(array_agg({value}){aggregate_filter}, ARRAY[])"
                result = self._array_aggregate(node, base, rows, value_type)
                if empty == "OrNull":
                    return f"IF({count} = 0, NULL, {result})"
                default = self._default_value(value_type, node)
                return f"IF({count} = 0, {default}, {result})"
            target = "count" if base == "countDistinct" else base
            distinct = "DISTINCT " if base == "countDistinct" else ""
            aggregate = f"{target}({distinct}{value}){aggregate_filter}"
            if empty == "OrNull":
                return f"IF({count} = 0, NULL, {aggregate})"
            if base in {"count", "countDistinct"}:
                return aggregate
            default = self._default_value(value_type, node)
            return f"coalesce({aggregate}, {default})"
        rows = f"coalesce(array_agg({value}){aggregate_filter}, ARRAY[])"
        if window_predicate:
            rows = f"filter({rows}, __hogql_array -> __hogql_array IS NOT NULL)"
        if array in {"ForEach", "Map"}:
            return self._container_aggregate(node, base, array, rows, value_type)
        if not isinstance(value_type, ast.ArrayType):
            self._invalid_function_arguments(node, f"{node.name} requires a resolved array type in Trino mode.")
        item_type = value_type.item_type
        values = f"flatten({rows})"
        result = self._array_aggregate(node, base, values, item_type)
        nullable_array_aggregate = not over and node.name.lower() in {"avgarray", "medianarray"}
        if empty or nullable_array_aggregate:
            default = "0" if base in {"count", "countDistinct"} else self._default_value(item_type, node)
            empty_value = "NULL" if empty == "OrNull" or nullable_array_aggregate else default
            result = f"IF({count} = 0, {empty_value}, {result})"
        return result

    def _container_aggregate(
        self, node: ast.Call, base: str, mode: str, rows: str, value_type: ast.ConstantType | None
    ) -> str:
        if mode == "ForEach":
            if not isinstance(value_type, ast.ArrayType):
                self._invalid_function_arguments(node, f"{node.name} requires a resolved array type in Trino mode.")
            maximum = "coalesce(array_max(transform(__hogql_rows, __hogql_row -> cardinality(__hogql_row))), 0)"
            positions = (
                f"filter(sequence(1, greatest({maximum}, 1)), __hogql_position -> __hogql_position <= {maximum})"
            )
            values = "transform(filter(__hogql_rows, __hogql_row -> cardinality(__hogql_row) >= __hogql_position), __hogql_row -> element_at(__hogql_row, __hogql_position))"
            aggregate = self._array_aggregate(node, base, values, value_type.item_type)
            result = f"transform({positions}, __hogql_position -> {aggregate})"
        else:
            if not isinstance(value_type, ast.MapType):
                self._invalid_function_arguments(node, f"{node.name} requires a resolved map type in Trino mode.")
            keys = "array_sort(array_distinct(flatten(transform(__hogql_rows, __hogql_row -> map_keys(__hogql_row)))))"
            values = "transform(filter(__hogql_rows, __hogql_row -> contains(map_keys(__hogql_row), __hogql_key)), __hogql_row -> element_at(__hogql_row, __hogql_key))"
            aggregate = self._array_aggregate(node, base, values, value_type.value_type)
            result = f"map_from_entries(transform({keys}, __hogql_key -> ROW(__hogql_key, {aggregate})))"
        return f"element_at(transform(ARRAY[{rows}], __hogql_rows -> {result}), 1)"

    def _array_aggregate(self, node: ast.Call, base: str, values: str, item_type: ast.ConstantType) -> str:
        values = f"filter({values}, __hogql_item -> __hogql_item IS NOT NULL)"
        default = "0" if base in {"count", "countDistinct"} else self._default_value(item_type, node)
        if base in {"sum", "avg"}:
            if not isinstance(item_type, (ast.IntegerType, ast.FloatType)):
                self._invalid_function_arguments(
                    node, f"{node.name} requires integer or float array items in Trino mode."
                )
            numeric_type = "DOUBLE" if base == "avg" or isinstance(item_type, ast.FloatType) else "BIGINT"
            total = f"reduce(__hogql_values, CAST(0 AS {numeric_type}), (__hogql_sum, __hogql_item) -> __hogql_sum + __hogql_item, __hogql_sum -> __hogql_sum)"
            no_values = "NULL" if item_type.nullable else ("nan()" if base == "avg" else "0")
            result = f"{total} / cardinality(__hogql_values)" if base == "avg" else total
            result = f"IF(cardinality(__hogql_values) = 0, {no_values}, {result})"
        elif base in {"min", "max"}:
            result = f"coalesce(array_{base}(__hogql_values), {default})"
        elif base == "median":
            if not isinstance(item_type, (ast.IntegerType, ast.FloatType)):
                self._invalid_function_arguments(node, f"{node.name} requires integer or float values in Trino mode.")
            median_values = "__hogql_values"
            if isinstance(item_type, ast.FloatType):
                median_values = "filter(__hogql_values, __hogql_value -> NOT is_nan(__hogql_value))"
            ordered = f"array_sort(transform({median_values}, __hogql_value -> CAST(__hogql_value AS DOUBLE)))"
            lower = "CAST(floor((cardinality(__hogql_median) - 1) / 2e0) AS BIGINT) + 1"
            upper = "CAST(ceil((cardinality(__hogql_median) - 1) / 2e0) AS BIGINT) + 1"
            result = (
                f"element_at(transform(ARRAY[{ordered}], __hogql_median -> "
                "IF(cardinality(__hogql_median) = 0, nan(), "
                f"(element_at(__hogql_median, {lower}) + element_at(__hogql_median, {upper})) / 2e0)), 1)"
            )
        elif base == "countDistinct":
            result = "cardinality(array_distinct(__hogql_values))"
        else:
            result = "cardinality(__hogql_values)"
        return f"element_at(transform(ARRAY[{values}], __hogql_values -> {result}), 1)"

    def _visit_array_first(self, node: ast.Call) -> str:
        if len(node.args) != 2 or not isinstance(node.args[0], ast.Lambda):
            self._invalid_function_arguments(node, f"{node.name} expects a lambda and array in Trino mode.")
        index = -1 if node.name.lower() == "arraylast" else 1
        filtered = f"element_at(filter({self.visit(node.args[1])}, {self.visit(node.args[0])}), {index})"
        array_type = node.args[1].type.resolve_constant_type(self.context) if node.args[1].type is not None else None
        if not isinstance(array_type, ast.ArrayType):
            self._unsupported(
                "TRINO_ARRAY_FIRST_TYPE_UNRESOLVED",
                "arrayFirst requires a resolved array type in Trino mode.",
                node,
            )
        return f"coalesce({filtered}, {self._default_value(array_type.item_type, node)})"

    def _visit_array_last_index(self, node: ast.Call) -> str:
        if len(node.args) != 2 or not isinstance(node.args[0], ast.Lambda) or len(node.args[0].args) != 1:
            self._invalid_function_arguments(
                node, "arrayLastIndex expects a one-argument lambda and array in Trino mode."
            )
        predicate = node.args[0]
        if not isinstance(predicate.expr, ast.Expr):
            self._invalid_function_arguments(node, "arrayLastIndex requires an expression lambda in Trino mode.")
        argument = self._print_identifier(predicate.args[0])
        matches = f"transform({self.visit(node.args[1])}, {argument} -> {self._visit_predicate(predicate.expr)})"
        state = "__hogql_last_index_state"
        matched = "__hogql_last_index_match"
        return (
            f"reduce({matches}, ROW(BIGINT '0', BIGINT '0'), "
            f"({state}, {matched}) -> ROW({state}[1] + 1, "
            f"IF(COALESCE({matched}, FALSE), {state}[1] + 1, {state}[2])), "
            f"{state} -> {state}[2])"
        )

    def _visit_count_distinct(self, node: ast.Call) -> str:
        if not node.args:
            self._invalid_function_arguments(node, "countDistinct expects at least one argument in Trino mode.")
        arguments = [self.visit(arg) for arg in node.args]
        value = arguments[0] if len(arguments) == 1 else f"ROW({', '.join(arguments)})"
        return f"count(DISTINCT {value})"

    def _visit_top_k(self, node: ast.Call) -> str:
        if (
            node.params is None
            or len(node.params) != 1
            or not isinstance(node.params[0], ast.Constant)
            or isinstance(node.params[0].value, bool)
            or not isinstance(node.params[0].value, int)
            or node.params[0].value <= 0
            or len(node.args) != 1
        ):
            self._invalid_function_arguments(node, "topK expects one positive integer parameter and one value.")
        count = node.params[0].value
        value = self.visit(node.args[0])
        entries = f"map_entries(histogram({value}))"
        ordered = (
            f"array_sort({entries}, (__hogql_left, __hogql_right) -> "
            "CASE WHEN __hogql_left[2] > __hogql_right[2] THEN -1 "
            "WHEN __hogql_left[2] < __hogql_right[2] THEN 1 ELSE 0 END)"
        )
        return f"transform(slice({ordered}, 1, {count}), __hogql_entry -> __hogql_entry[1])"

    def _visit_to_decimal(self, node: ast.Call) -> str:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, "toDecimal expects a value and scale in Trino mode.")
        scale = node.args[1]
        if not isinstance(scale, ast.Constant) or isinstance(scale.value, bool) or not isinstance(scale.value, int):
            self._unsupported(
                "TRINO_DECIMAL_NON_CONSTANT_SCALE",
                "toDecimal requires a constant integer scale in Trino mode.",
                node,
            )
        if scale.value < 0 or scale.value > CLICKHOUSE_DECIMAL_MAX_SCALE[64]:
            self._unsupported(
                "TRINO_DECIMAL_SCALE_OUT_OF_RANGE",
                f"toDecimal scale must be between 0 and {CLICKHOUSE_DECIMAL_MAX_SCALE[64]} in Trino mode.",
                node,
            )
        return self._visit_accurate_cast(
            ast.Call(name="accurateCastOrNull", args=[node.args[0], ast.Constant(value=f"Decimal64({scale.value})")]),
            nullable=True,
        )

    def _visit_to_nullable_string(self, node: ast.Call) -> str:
        if len(node.args) != 1:
            self._invalid_function_arguments(node, "toNullableString expects one argument in Trino mode.")
        value_type = self._resolve_type(node.args[0])
        if isinstance(node.args[0], ast.Constant) and node.args[0].value is None:
            return "CAST(NULL AS VARCHAR)"
        if not isinstance(value_type, (ast.StringType, ast.IntegerType, ast.BooleanType, ast.DateType)):
            self._invalid_function_arguments(
                node, "toNullableString supports string, integer, boolean, and date values in Trino mode."
            )
        value = self.visit(node.args[0])
        if isinstance(value_type, ast.StringType):
            return value
        if isinstance(value_type, ast.BooleanType):
            return f"IF({value} IS NULL, NULL, IF({value}, '1', '0'))"
        return f"CAST({value} AS VARCHAR)"

    def _visit_city_hash_64(self, node: ast.Call) -> str:
        # ch_cityhash64 comes from the trino-posthog-functions plugin in the PostHog Trino fork.
        # It returns DECIMAL(20,0), so values equal ClickHouse's UInt64.
        # ClickHouse hashes an integer as its unsigned bit pattern at the integer's own width,
        # so the plugin has one overload per Trino integer width.
        value = self._visit_unary_arg(node)
        value_type = self._resolve_type(node.args[0])
        if isinstance(value_type, ast.StringType):
            return f"ch_cityhash64({value})"
        if isinstance(value_type, ast.BooleanType):
            return f"ch_cityhash64(CAST({value} AS TINYINT))"
        if isinstance(value_type, ast.IntegerType):
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, int):
                return f"ch_cityhash64(CAST({value} AS {self._city_hash_64_literal_type(node, arg.value)}))"
            return f"ch_cityhash64({value})"
        self._invalid_function_arguments(
            node, "cityHash64 in Trino mode supports only one String, integer or boolean argument."
        )

    def _city_hash_64_literal_type(self, node: ast.Call, value: int) -> str:
        # ClickHouse types an integer literal as the smallest type that fits it.
        if value > 2**63 - 1:
            self._invalid_function_arguments(
                node, "cityHash64 in Trino mode supports integer literals up to 9223372036854775807."
            )
        if value >= -(2**7):
            return "TINYINT" if value < 0 else "BIGINT"
        if value >= -(2**15):
            return "SMALLINT"
        if value >= -(2**31):
            return "INTEGER"
        return "BIGINT"

    def _visit_to_timestamp(self, node: ast.Call) -> str:
        if len(node.args) != 1 or not isinstance(self._resolve_type(node.args[0]), ast.IntegerType):
            self._invalid_function_arguments(node, "to_timestamp requires one integer Unix timestamp in Trino mode.")
        return f"CAST(from_unixtime(CAST({self.visit(node.args[0])} AS DOUBLE)) AS TIMESTAMP)"

    def _visit_default_value_of_type_name(self, node: ast.Call) -> str:
        if len(node.args) != 1 or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
            self._invalid_function_arguments(
                node, "defaultValueOfTypeName requires one constant type name in Trino mode."
            )
        type_name = "".join(node.args[0].value.split())
        normalized = type_name.lower()
        if normalized.startswith("nullable(") and normalized.endswith(")"):
            target = self._trino_json_type(type_name[9:-1], node)
            return f"CAST(NULL AS {target})"
        if normalized.startswith("array(") or normalized.startswith("map("):
            target = self._trino_json_type(type_name, node)
            empty = "ARRAY[]" if normalized.startswith("array(") else "map(ARRAY[], ARRAY[])"
            return f"CAST({empty} AS {target})"
        defaults = {
            "bool": ("false", "BOOLEAN"),
            "date": ("DATE '1970-01-01'", "DATE"),
            "datetime": ("TIMESTAMP '1970-01-01 00:00:00'", "TIMESTAMP"),
            "float32": ("REAL '0'", "REAL"),
            "float64": ("DOUBLE '0'", "DOUBLE"),
            "int8": ("0", "TINYINT"),
            "int16": ("0", "SMALLINT"),
            "int32": ("0", "INTEGER"),
            "int64": ("0", "BIGINT"),
            "string": ("''", "VARCHAR"),
            "uint8": ("0", "SMALLINT"),
            "uint16": ("0", "INTEGER"),
            "uint32": ("0", "BIGINT"),
            "uint64": ("0", "DECIMAL(20, 0)"),
            "uuid": ("UUID '00000000-0000-0000-0000-000000000000'", "UUID"),
        }
        if normalized not in defaults:
            self._invalid_function_arguments(
                node, f"defaultValueOfTypeName does not support type '{type_name}' in Trino mode."
            )
        value, target = defaults[normalized]
        return f"CAST({value} AS {target})"

    def _visit_date_name(self, node: ast.Call) -> str:
        if len(node.args) != 2 or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
            self._invalid_function_arguments(node, "dateName requires a constant date part in Trino mode.")
        unit = node.args[0].value.lower()
        value = self.visit(node.args[1])
        formats = {"month": "%M", "weekday": "%W"}
        if unit in formats:
            return f"date_format(CAST({value} AS TIMESTAMP), '{formats[unit]}')"
        extract_units = {
            "year": "year",
            "quarter": "quarter",
            "week": "week",
            "day": "day",
            "hour": "hour",
            "minute": "minute",
            "second": "second",
        }
        if unit not in extract_units:
            self._invalid_function_arguments(node, f"dateName does not support date part '{unit}' in Trino mode.")
        return f"CAST({extract_units[unit]}(CAST({value} AS TIMESTAMP)) AS VARCHAR)"

    def _visit_tuple_element(self, node: ast.Call) -> str:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, "tupleElement expects a tuple and index in Trino mode.")
        index = node.args[1]
        if not isinstance(index, ast.Constant) or isinstance(index.value, bool) or not isinstance(index.value, int):
            self._unsupported(
                "TRINO_TUPLE_ELEMENT_NON_CONSTANT_INDEX",
                "tupleElement requires a constant integer index in Trino mode.",
                node,
            )
        if index.value < 1:
            self._unsupported(
                "TRINO_TUPLE_ELEMENT_INDEX_OUT_OF_RANGE",
                "tupleElement index must be positive in Trino mode.",
                node,
            )
        source = node.args[0]
        if isinstance(source, ast.Call) and source.name.lower() == "tuple":
            if index.value > len(source.args):
                self._unsupported(
                    "TRINO_TUPLE_ELEMENT_INDEX_OUT_OF_RANGE",
                    "tupleElement index is out of range in Trino mode.",
                    node,
                )
            return self.visit(source.args[index.value - 1])
        if isinstance(source, ast.Call) and source.name.lower() == "ipv6cidrtorange" and index.value <= 2:
            return ipv6_cidr_range_bound([self.visit(arg) for arg in source.args], index.value)
        return f"({self.visit(source)})[{index.value}]"

    def _visit_tuple_to_name_value_pairs(self, node: ast.Call) -> str:
        if len(node.args) != 1:
            self._invalid_function_arguments(node, "tupleToNameValuePairs expects one tuple in Trino mode.")
        tuple_type = self._resolve_type(node.args[0])
        if not isinstance(tuple_type, ast.TupleType) or not tuple_type.item_types:
            self._invalid_function_arguments(node, "tupleToNameValuePairs requires a resolved non-empty tuple type.")
        names = tuple_type.field_names
        entries = [
            f"ROW({self._string_literal((names[index] if index < len(names) else None) or str(index + 1))}, "
            f"__hogql_named_tuple[{index + 1}])"
            for index in range(len(tuple_type.item_types))
        ]
        return (
            f"element_at(transform(ARRAY[{self.visit(node.args[0])}], __hogql_named_tuple -> "
            f"ARRAY[{', '.join(entries)}]), 1)"
        )

    def _visit_round_bankers(self, node: ast.Call) -> str:
        if len(node.args) not in {1, 2}:
            self._invalid_function_arguments(node, "roundBankers expects a value and optional constant precision.")
        precision = node.args[1] if len(node.args) == 2 else ast.Constant(value=0)
        if (
            not isinstance(precision, ast.Constant)
            or type(precision.value) is not int
            or not -18 <= precision.value <= 18
        ):
            self._unsupported(
                "TRINO_ROUND_BANKERS_PRECISION_UNSUPPORTED",
                "roundBankers requires a constant precision between -18 and 18.",
                node,
            )
        digits = precision.value
        source = self.visit(node.args[0])
        value = "__hogql_round_value"
        if isinstance(self._resolve_type(node.args[0]), ast.FloatType):
            return self._round_double_half_even(source, digits, value)
        step = "0." + "0" * (digits - 1) + "1" if digits > 0 else "1" + "0" * -digits
        half = "0." + "0" * digits + "5" if digits >= 0 else "5" + "0" * (-digits - 1)
        rounded = f"round({value}, {digits})"
        return (
            f"element_at(transform(ARRAY[{source}], {value} -> "
            f"CASE WHEN abs({value} - {rounded}) = DECIMAL '{half}' "
            f"AND mod({rounded}, DECIMAL '{step}' * 2) <> 0 "
            f"THEN {rounded} - sign({value}) * DECIMAL '{step}' ELSE {rounded} END), 1)"
        )

    @staticmethod
    def _round_double_half_even(source: str, digits: int, value: str) -> str:
        scale = f"power(10, {abs(digits)})"
        scaled = f"({source} * {scale})" if digits >= 0 else f"({source} / {scale})"
        unscale = "/" if digits >= 0 else "*"
        rounded = f"round({value})"
        return (
            f"element_at(transform(ARRAY[{scaled}], {value} -> "
            f"(CASE WHEN abs({value} - floor({value})) = 0.5 AND mod({rounded}, 2) <> 0 "
            f"THEN {rounded} - sign({value}) ELSE {rounded} END) {unscale} {scale}), 1)"
        )

    def _visit_constant_regex(self, node: ast.Call) -> str:
        name = node.name.lower()
        replacing = name == "replaceregexpone"
        indexed = name == "regexpextract"
        expected_counts = {2, 3} if indexed else {3} if replacing else {2}
        if len(node.args) not in expected_counts:
            self._invalid_function_arguments(node, f"{node.name} has an invalid argument count.")
        pattern = node.args[1]
        if not isinstance(pattern, ast.Constant) or not isinstance(pattern.value, str):
            self._unsupported("TRINO_REGEX_CONSTANT_REQUIRED", f"{node.name} requires a constant pattern.", node)
        if "(?P" in pattern.value:
            self._unsupported(
                "TRINO_REGEX_PATTERN_UNSUPPORTED", "Named Python regex groups are not supported in Trino mode.", node
            )
        try:
            groups = re.compile(pattern.value).groups
        except re.error:
            self._unsupported(
                "TRINO_REGEX_PATTERN_UNSUPPORTED", "The regular expression cannot be analyzed statically.", node
            )
        value = self.visit(node.args[0])
        if not replacing:
            regex = self._string_literal("(?s)" + pattern.value)
            if indexed:
                default_group = 1 if groups else 0
                group_index_node = node.args[2] if len(node.args) == 3 else ast.Constant(value=default_group)
                if (
                    not isinstance(group_index_node, ast.Constant)
                    or isinstance(group_index_node.value, bool)
                    or not isinstance(group_index_node.value, int)
                    or group_index_node.value < 0
                    or group_index_node.value > groups
                ):
                    self._invalid_function_arguments(
                        node, "regexpExtract requires a valid constant capture-group index."
                    )
                extracted = f"regexp_extract({value}, {regex}, {group_index_node.value})"
                result = f"coalesce({extracted}, '')"
                value_type = self._resolve_type(node.args[0])
                return f"IF({value} IS NULL, NULL, {result})" if value_type and value_type.nullable else result
            if groups < 1 or groups > 20:
                self._unsupported(
                    "TRINO_REGEX_GROUPS_UNSUPPORTED",
                    f"{node.name} requires between 1 and 20 capture groups.",
                    node,
                )
            columns = [f"regexp_extract_all({value}, {regex}, {i})" for i in range(1, groups + 1)]
            if name == "extractgroups":
                match = f"regexp_extract({value}, {regex}, 0)"
                entries = ", ".join(
                    f"coalesce(regexp_extract({value}, {regex}, {index}), '')" for index in range(1, groups + 1)
                )
                return f"IF({match} IS NULL, ARRAY[], ARRAY[{entries}])"
            if name == "extractallgroupshorizontal":
                entries = ", ".join(
                    f"transform({column}, __hogql_group -> coalesce(__hogql_group, ''))" for column in columns
                )
                return f"ARRAY[{entries}]"
            matches = f"regexp_extract_all({value}, {regex}, 0)"
            indexes = (
                f"filter(sequence(1, greatest(cardinality({matches}), 1)), "
                f"__hogql_index -> __hogql_index <= cardinality({matches}))"
            )
            entries = ", ".join(f"coalesce(element_at({column}, __hogql_index), '')" for column in columns)
            return f"transform({indexes}, __hogql_index -> ARRAY[{entries}])"
        replacement = node.args[2]
        if not isinstance(replacement, ast.Constant) or not isinstance(replacement.value, str):
            self._unsupported(
                "TRINO_REGEX_CONSTANT_REQUIRED", "replaceRegexpOne requires a constant replacement.", node
            )
        if re.search(r"\\[1-9]", pattern.value):
            self._unsupported(
                "TRINO_REGEX_PATTERN_UNSUPPORTED",
                "replaceRegexpOne requires a pattern without backreferences.",
                node,
            )
        parts = ["__hogql_match[1]"]
        index = 0
        while index < len(replacement.value):
            char = replacement.value[index]
            if char == "\\" and index + 1 < len(replacement.value):
                index += 1
                char = replacement.value[index]
                if char in "0123456789":
                    if int(char) > groups:
                        self._invalid_function_arguments(node, "Replacement refers to a missing capture group.")
                    parts.append(f"coalesce(__hogql_match[{int(char) + 2}], '')")
                    index += 1
                    continue
            parts.append(self._string_literal(char))
            index += 1
        parts.append(f"__hogql_match[{groups + 3}]")
        regex = self._string_literal(r"(?s)\A(.*?)(" + pattern.value + r")(.*)\z")
        substitute = " || ".join(parts)
        return f"regexp_replace({value}, {regex}, __hogql_match -> {substitute})"

    def _visit_extract(self, node: ast.Call) -> str:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, "extract expects exactly 2 arguments in Trino mode.")
        pattern = node.args[1]
        if not isinstance(pattern, ast.Constant) or not isinstance(pattern.value, str):
            self._unsupported(
                "TRINO_EXTRACT_DYNAMIC_PATTERN_UNSUPPORTED",
                "extract requires a constant regular expression in Trino mode.",
                node,
            )
        group = self._first_regex_capture_group(pattern.value)
        extracted = f"regexp_extract({self.visit(node.args[0])}, {self.visit(pattern)}, {group})"
        return f"coalesce({extracted}, {self.visit(ast.Constant(value=''))})"

    def _first_regex_capture_group(self, pattern: str) -> int:
        escaped = False
        in_character_class = False
        for index, character in enumerate(pattern):
            if escaped:
                escaped = False
                continue
            if character == "\\":
                escaped = True
                continue
            if character == "[":
                in_character_class = True
                continue
            if character == "]":
                in_character_class = False
                continue
            if character == "(" and not in_character_class and pattern[index + 1 : index + 2] != "?":
                return 1
        return 0

    def _visit_quantile(self, node: ast.Call, *, filtered: bool) -> str:
        expected_arguments = 2 if filtered else 1
        if len(node.args) != expected_arguments or node.params is None or len(node.params) != 1:
            self._invalid_function_arguments(node, f"{node.name} expects one percentile parameter in Trino mode.")
        aggregate = f"approx_percentile({self.visit(node.args[0])}, {self.visit(node.params[0])})"
        if filtered:
            aggregate += f" FILTER (WHERE {self._visit_predicate(node.args[1])})"
        return aggregate

    def _visit_quantiles(self, node: ast.Call, *, over: str = "") -> str:
        filtered = node.name.lower().endswith("if")
        if (
            len(node.args) != (2 if filtered else 1)
            or not node.params
            or node.distinct
            or node.order_by
            or node.within_group
        ):
            self._invalid_function_arguments(node, f"{node.name} has unsupported arguments in Trino mode.")
        percentile_values: list[int | float] = []
        for percentile in node.params:
            if (
                not isinstance(percentile, ast.Constant)
                or isinstance(percentile.value, bool)
                or not isinstance(percentile.value, (int, float))
                or not 0 <= percentile.value <= 1
            ):
                self._invalid_function_arguments(
                    node, f"{node.name} requires constant percentiles between zero and one."
                )
            assert isinstance(percentile.value, (int, float))
            percentile_values.append(percentile.value)
        value_type = self._resolve_type(node.args[0])
        if not isinstance(value_type, (ast.IntegerType, ast.FloatType)):
            self._invalid_function_arguments(node, f"{node.name} requires an integer or float value in Trino mode.")
        source = f"CAST({self.visit(node.args[0])} AS DOUBLE)"
        value = f"element_at(transform(ARRAY[{source}], __hogql_quantile -> IF(is_nan(__hogql_quantile), NULL, __hogql_quantile)), 1)"
        predicates = [self._visit_predicate(node.args[1])] if filtered else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        predicate_sql = " AND ".join(f"({predicate})" for predicate in predicates)
        aggregate_filter = f" FILTER (WHERE {predicate_sql})" if predicates and not over else ""
        if predicates and over:
            value = f"IF({predicate_sql}, {value}, NULL)"
        percentiles = ", ".join(f"DOUBLE '{percentile}'" for percentile in percentile_values)
        default = f"repeat(nan(), {len(node.params)})"
        return f"coalesce(approx_percentile({value}, ARRAY[{percentiles}]){aggregate_filter}{over}, {default})"

    def _visit_weighted_average(self, node: ast.Call, *, over: str = "") -> str:
        filtered = node.name.lower().endswith("if")
        if (
            len(node.args) != (3 if filtered else 2)
            or node.params
            or node.distinct
            or node.order_by
            or node.within_group
        ):
            self._invalid_function_arguments(node, f"{node.name} requires a value and a weight in Trino mode.")
        value_type = self._resolve_type(node.args[0])
        weight_type = self._resolve_type(node.args[1])
        if not isinstance(value_type, (ast.IntegerType, ast.FloatType)) or not isinstance(
            weight_type, (ast.IntegerType, ast.FloatType)
        ):
            self._invalid_function_arguments(node, f"{node.name} requires integer or float arguments in Trino mode.")
        predicates = [self._visit_predicate(node.args[2])] if filtered else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        predicate_sql = " AND ".join(f"({predicate})" for predicate in predicates)
        aggregate_filter = f" FILTER (WHERE {predicate_sql})" if predicates and not over else ""
        row = f"ROW({self.visit(node.args[0])}, {self.visit(node.args[1])})"
        if predicates and over:
            row = f"IF({predicate_sql}, {row}, NULL)"
        rows = f"array_agg({row}){aggregate_filter}{over}"
        rows = f"filter(coalesce({rows}, ARRAY[]), __hogql_pair -> __hogql_pair[1] IS NOT NULL AND __hogql_pair[2] IS NOT NULL)"
        floating = isinstance(weight_type, ast.FloatType)
        number_type = "DOUBLE" if floating else "BIGINT"
        value = "__hogql_pair[1]"
        if not floating and isinstance(value_type, ast.FloatType):
            value = f"truncate({value})"
        value = f"CAST({value} AS {number_type})"
        weight = f"CAST(__hogql_pair[2] AS {number_type})"
        state_type = f"ROW(numerator {number_type}, denominator {number_type})"
        result = (
            f"reduce(__hogql_weighted_rows, CAST(ROW(0, 0) AS {state_type}), "
            f"(__hogql_fraction, __hogql_pair) -> CAST(ROW(__hogql_fraction[1] + {value} * {weight}, "
            f"__hogql_fraction[2] + {weight}) AS {state_type}), "
            "__hogql_fraction -> CAST(__hogql_fraction[1] AS DOUBLE) / CAST(__hogql_fraction[2] AS DOUBLE))"
        )
        if not floating:
            valid = "__hogql_pair[1] >= 0 AND __hogql_pair[2] >= 0"
            if isinstance(value_type, ast.FloatType):
                valid += " AND is_finite(__hogql_pair[1])"
            result = f"IF(all_match(__hogql_weighted_rows, __hogql_pair -> {valid}), {result}, fail('Integer weights require non-negative finite values and non-negative weights'))"
        if value_type.nullable or weight_type.nullable:
            result = f"IF(cardinality(__hogql_weighted_rows) = 0, NULL, {result})"
        return f"element_at(transform(ARRAY[{rows}], __hogql_weighted_rows -> {result}), 1)"

    def _visit_percentile_within_group(self, node: ast.Call, *, continuous: bool) -> str:
        if (
            len(node.params or []) != 1
            or node.args
            or len(node.within_group or []) != 1
            or node.distinct
            or node.order_by
        ):
            self._invalid_function_arguments(node, f"{node.name} requires one percentile and one ordering expression.")
        percentile = (node.params or [])[0]
        if (
            not isinstance(percentile, ast.Constant)
            or isinstance(percentile.value, bool)
            or not isinstance(percentile.value, (int, float))
            or not 0 <= percentile.value <= 1
        ):
            self._invalid_function_arguments(node, f"{node.name} requires a constant percentile between zero and one.")
        ordering = (node.within_group or [])[0]
        value = self.visit(ordering.expr)
        aggregate_filter = (
            f" FILTER (WHERE {self._visit_predicate(node.filter_expr)})" if node.filter_expr is not None else ""
        )
        item = f"CAST({value} AS DOUBLE)" if continuous else value
        values = f"filter(array_agg({item}){aggregate_filter}, __hogql_percentile_value -> __hogql_percentile_value IS NOT NULL)"
        values = f"array_sort({values})"
        if ordering.order == "DESC":
            values = f"reverse({values})"
        count = "cardinality(__hogql_percentile_values)"
        if continuous:
            position = f"DOUBLE '{percentile.value}' * ({count} - 1) + 1"
            lower = f"element_at(__hogql_percentile_values, CAST(floor({position}) AS BIGINT))"
            upper = f"element_at(__hogql_percentile_values, CAST(ceil({position}) AS BIGINT))"
            result = f"{lower} + ({position} - floor({position})) * ({upper} - {lower})"
        else:
            index = f"greatest(CAST(ceil(DOUBLE '{percentile.value}' * {count}) AS BIGINT), 1)"
            result = f"element_at(__hogql_percentile_values, {index})"
        return (
            f"element_at(transform(ARRAY[{values}], __hogql_percentile_values -> IF({count} = 0, NULL, {result})), 1)"
        )

    def _visit_sample_statistic(self, node: ast.Call) -> str:
        name = node.name.lower()
        filtered = name.endswith("if")
        base_name = name[:-2] if filtered else name
        targets = {
            "stddevsamp": "stddev_samp",
            "varsamp": "var_samp",
            "covarsamp": "covar_samp",
            "corr": "corr",
        }
        argument_count = 2 if base_name in {"covarsamp", "corr"} else 1
        if len(node.args) != argument_count + int(filtered) or node.params or node.distinct or node.order_by:
            self._invalid_function_arguments(node, f"{node.name} has unsupported arguments in Trino mode.")
        value_nodes = node.args[:argument_count]
        value_types = [self._resolve_type(argument) for argument in value_nodes]
        if any(not isinstance(value_type, (ast.IntegerType, ast.FloatType)) for value_type in value_types):
            self._invalid_function_arguments(node, f"{node.name} requires numeric arguments in Trino mode.")
        values = [self.visit(argument) for argument in value_nodes]
        predicates = [self._visit_predicate(node.args[-1])] if filtered else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        filter_sql = (
            f" FILTER (WHERE {' AND '.join(f'({predicate})' for predicate in predicates)})" if predicates else ""
        )
        result = f"{targets[base_name]}({', '.join(values)}){filter_sql}"
        result = f"coalesce({result}, CAST('NaN' AS DOUBLE))"
        if any(value_type.nullable for value_type in value_types if value_type is not None):
            present = " AND ".join(f"{value} IS NOT NULL" for value in values)
            if predicates:
                present += " AND " + " AND ".join(f"({predicate})" for predicate in predicates)
            result = f"IF(count_if({present}) = 0, NULL, {result})"
        return result

    def _visit_statistical_aggregate(self, node: ast.Call, *, over: str = "") -> str:
        name = node.name.lower()
        filtered = name.endswith("if")
        regression = name.startswith("simplelinearregression")
        argument_count = 2 if regression else 1
        expected_count = argument_count + int(filtered)
        if len(node.args) != expected_count or node.params or node.distinct or node.order_by or node.within_group:
            self._invalid_function_arguments(node, f"{node.name} has unsupported arguments in Trino mode.")
        argument_types = [self._resolve_type(argument) for argument in node.args[:argument_count]]
        if any(not isinstance(argument_type, (ast.IntegerType, ast.FloatType)) for argument_type in argument_types):
            self._invalid_function_arguments(node, f"{node.name} requires integer or float arguments in Trino mode.")
        predicates = [self._visit_predicate(node.args[-1])] if filtered else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        predicate_sql = " AND ".join(f"({predicate})" for predicate in predicates)
        values = [f"CAST({self.visit(argument)} AS DOUBLE)" for argument in node.args[:argument_count]]
        value = f"ROW({', '.join(values)})" if regression else values[0]
        aggregate_filter = f" FILTER (WHERE {predicate_sql})" if predicates and not over else ""
        if predicates and over:
            value = f"IF({predicate_sql}, {value}, NULL)"
        rows = f"coalesce(array_agg({value}){aggregate_filter}{over}, ARRAY[])"
        if regression:
            rows = f"filter({rows}, __hogql_value -> __hogql_value[1] IS NOT NULL AND __hogql_value[2] IS NOT NULL)"
            result = self._linear_regression_from_array()
        else:
            rows = f"filter({rows}, __hogql_value -> __hogql_value IS NOT NULL)"
            result = self._moment_statistic_from_array(name)
        nullable_result = any(
            argument_type.nullable for argument_type in argument_types if argument_type is not None
        ) and not (regression and filtered)
        if nullable_result:
            result = f"IF(cardinality(__hogql_stat_rows) = 0, NULL, {result})"
        return f"element_at(transform(ARRAY[{rows}], __hogql_stat_rows -> {result}), 1)"

    def _visit_group_array(self, node: ast.Call) -> str:
        conditional = node.name.lower().endswith("if")
        if len(node.args) != (2 if conditional else 1) or node.within_group is not None:
            self._invalid_function_arguments(
                node, f"{node.name} expects one value{' and a condition' if conditional else ''} in Trino mode."
            )
        predicates = [self._visit_predicate(node.args[1])] if conditional else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        distinct = "DISTINCT " if node.distinct or node.name.lower().startswith("groupuniq") else ""
        order_by = f" ORDER BY {', '.join(self.visit(order) for order in node.order_by)}" if node.order_by else ""
        aggregate_filter = (
            f" FILTER (WHERE {' AND '.join(f'({predicate})' for predicate in predicates)})" if predicates else ""
        )
        values = trino_group_array(f"array_agg({distinct}{self.visit(node.args[0])}{order_by}){aggregate_filter}")
        if not node.params:
            return values
        max_size = node.params[0]
        if (
            len(node.params) != 1
            or not isinstance(max_size, ast.Constant)
            or isinstance(max_size.value, bool)
            or not isinstance(max_size.value, int)
            or max_size.value <= 0
        ):
            self._invalid_function_arguments(node, f"{node.name} expects one positive integer max size in Trino mode.")
        return f"slice({values}, 1, {max_size.value})"

    def _visit_unique_array_aggregate(self, node: ast.Call, *, over: str = "") -> str:
        filtered = node.name.lower().endswith("if")
        if len(node.args) != (2 if filtered else 1) or node.distinct or node.order_by or node.within_group:
            self._invalid_function_arguments(node, f"{node.name} has unsupported arguments in Trino mode.")
        if node.params:
            if (
                len(node.params) != 1
                or not isinstance(node.params[0], ast.Constant)
                or isinstance(node.params[0].value, bool)
                or not isinstance(node.params[0].value, int)
                or node.params[0].value <= 0
            ):
                self._invalid_function_arguments(node, f"{node.name} requires one positive integer parameter.")
            limit = node.params[0].value
        else:
            limit = None
        value_type = self._resolve_type(node.args[0])
        if not isinstance(value_type, ast.ArrayType):
            self._invalid_function_arguments(node, f"{node.name} requires an array in Trino mode.")
        predicates = [self._visit_predicate(node.args[1])] if filtered else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        predicate_sql = " AND ".join(f"({predicate})" for predicate in predicates)
        value = self.visit(node.args[0])
        aggregate_filter = f" FILTER (WHERE {predicate_sql})" if predicates and not over else ""
        if predicates and over:
            value = f"IF({predicate_sql}, {value}, NULL)"
        arrays = f"filter(coalesce(array_agg({value}){aggregate_filter}{over}, ARRAY[]), __hogql_array -> __hogql_array IS NOT NULL)"
        result = "array_distinct(filter(flatten(__hogql_arrays), __hogql_value -> __hogql_value IS NOT NULL))"
        if limit is not None:
            result = f"slice({result}, 1, {limit})"
        return f"element_at(transform(ARRAY[{arrays}], __hogql_arrays -> {result}), 1)"

    def _visit_moving_array_aggregate(self, node: ast.Call, *, over: str = "") -> str:
        name = node.name.lower()
        filtered = name.endswith("if")
        average = "avg" in name
        if (
            len(node.args) != (2 if filtered else 1)
            or node.params
            or node.distinct
            or node.order_by
            or node.within_group
        ):
            self._invalid_function_arguments(node, f"{node.name} has unsupported arguments in Trino mode.")
        value_type = self._resolve_type(node.args[0])
        if not isinstance(value_type, (ast.IntegerType, ast.FloatType)):
            self._invalid_function_arguments(node, f"{node.name} requires an integer or float value in Trino mode.")
        predicates = [self._visit_predicate(node.args[1])] if filtered else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        predicate_sql = " AND ".join(f"({predicate})" for predicate in predicates)
        number_type = "DOUBLE" if average or isinstance(value_type, ast.FloatType) else "BIGINT"
        value = f"CAST({self.visit(node.args[0])} AS {number_type})"
        aggregate_filter = f" FILTER (WHERE {predicate_sql})" if predicates and not over else ""
        if predicates and over:
            value = f"IF({predicate_sql}, {value}, NULL)"
        values = f"filter(coalesce(array_agg({value}){aggregate_filter}{over}, ARRAY[]), __hogql_value -> __hogql_value IS NOT NULL)"
        state_type = f"ROW(total {number_type}, items ARRAY({number_type}))"
        state = (
            f"reduce(__hogql_moving_values, CAST(ROW(0, ARRAY[]) AS {state_type}), "
            "(__hogql_state, __hogql_value) -> CAST(ROW("
            "__hogql_state[1] + __hogql_value, "
            "concat(__hogql_state[2], ARRAY[__hogql_state[1] + __hogql_value])"
            f") AS {state_type}), __hogql_state -> __hogql_state[2])"
        )
        if average:
            state = f"transform({state}, __hogql_total -> __hogql_total / cardinality(__hogql_moving_values))"
        return f"element_at(transform(ARRAY[{values}], __hogql_moving_values -> {state}), 1)"

    def _visit_delta_sum(self, node: ast.Call, *, over: str = "") -> str:
        filtered = node.name.lower().endswith("if")
        if (
            len(node.args) != (2 if filtered else 1)
            or node.params
            or node.distinct
            or node.order_by
            or node.within_group
        ):
            self._invalid_function_arguments(node, f"{node.name} has unsupported arguments in Trino mode.")
        value_type = self._resolve_type(node.args[0])
        if not isinstance(value_type, (ast.IntegerType, ast.FloatType)):
            self._invalid_function_arguments(node, f"{node.name} requires an integer or float value in Trino mode.")
        predicates = [self._visit_predicate(node.args[1])] if filtered else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        predicate_sql = " AND ".join(f"({predicate})" for predicate in predicates)
        number_type = "DOUBLE" if isinstance(value_type, ast.FloatType) else "BIGINT"
        value = f"CAST({self.visit(node.args[0])} AS {number_type})"
        aggregate_filter = f" FILTER (WHERE {predicate_sql})" if predicates and not over else ""
        if predicates and over:
            value = f"IF({predicate_sql}, {value}, NULL)"
        values = f"filter(coalesce(array_agg({value}){aggregate_filter}{over}, ARRAY[]), __hogql_value -> __hogql_value IS NOT NULL)"
        state_type = f"ROW(seen BOOLEAN, previous {number_type}, total {number_type})"
        zero = "DOUBLE '0'" if number_type == "DOUBLE" else "BIGINT '0'"
        result = (
            f"reduce(__hogql_delta_values, CAST(ROW(false, {zero}, {zero}) AS {state_type}), "
            "(__hogql_state, __hogql_value) -> CAST(ROW(true, __hogql_value, "
            "__hogql_state[3] + IF(__hogql_state[1] AND __hogql_state[2] < __hogql_value, "
            "__hogql_value - __hogql_state[2], 0)"
            f") AS {state_type}), __hogql_state -> __hogql_state[3])"
        )
        return f"element_at(transform(ARRAY[{values}], __hogql_delta_values -> {result}), 1)"

    def _visit_max_intersections(self, node: ast.Call, *, over: str = "") -> str:
        name = node.name.lower()
        filtered = name.endswith("if")
        position_result = "position" in name
        if (
            len(node.args) != (3 if filtered else 2)
            or node.params
            or node.distinct
            or node.order_by
            or node.within_group
        ):
            self._invalid_function_arguments(node, f"{node.name} has unsupported arguments in Trino mode.")
        value_types = [self._resolve_type(argument) for argument in node.args[:2]]
        if any(not isinstance(value_type, (ast.IntegerType, ast.FloatType)) for value_type in value_types):
            self._invalid_function_arguments(node, f"{node.name} requires integer or float interval bounds.")
        numeric_type = (
            "DOUBLE" if any(isinstance(value_type, ast.FloatType) for value_type in value_types) else "BIGINT"
        )
        predicates = [self._visit_predicate(node.args[2])] if filtered else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        predicate_sql = " AND ".join(f"({predicate})" for predicate in predicates)
        row = f"ROW(CAST({self.visit(node.args[0])} AS {numeric_type}), CAST({self.visit(node.args[1])} AS {numeric_type}))"
        aggregate_filter = f" FILTER (WHERE {predicate_sql})" if predicates and not over else ""
        if predicates and over:
            row = f"IF({predicate_sql}, {row}, NULL)"
        rows = f"filter(coalesce(array_agg({row}){aggregate_filter}{over}, ARRAY[]), __hogql_row -> __hogql_row IS NOT NULL)"
        valid_rows = (
            "filter(__hogql_intersection_rows, __hogql_row -> "
            "__hogql_row[1] IS NOT NULL AND __hogql_row[2] IS NOT NULL AND __hogql_row[1] < __hogql_row[2])"
        )
        events = (
            "flatten(transform(__hogql_valid_intervals, __hogql_row -> "
            "ARRAY[ROW(__hogql_row[1], BIGINT '1'), ROW(__hogql_row[2], BIGINT '-1')]))"
        )
        ordered = (
            f"array_sort({events}, (__hogql_left, __hogql_right) -> CASE "
            "WHEN __hogql_left[1] < __hogql_right[1] THEN -1 "
            "WHEN __hogql_left[1] > __hogql_right[1] THEN 1 "
            "WHEN __hogql_left[2] < __hogql_right[2] THEN -1 "
            "WHEN __hogql_left[2] > __hogql_right[2] THEN 1 ELSE 0 END)"
        )
        state_type = f"ROW(current_count BIGINT, maximum_count BIGINT, first_position {numeric_type})"
        current = "__hogql_state[1] + __hogql_event[2]"
        scan = (
            f"reduce({ordered}, CAST(ROW(0, 0, 0) AS {state_type}), (__hogql_state, __hogql_event) -> "
            f"CAST(ROW({current}, greatest(__hogql_state[2], {current}), "
            f"IF({current} > __hogql_state[2], __hogql_event[1], __hogql_state[3])) AS {state_type}), "
            "__hogql_state -> __hogql_state)"
        )
        result = f"__hogql_intersection_state[{3 if position_result else 2}]"
        result = f"element_at(transform(ARRAY[{scan}], __hogql_intersection_state -> {result}), 1)"
        if any(value_type.nullable for value_type in value_types if value_type is not None):
            has_null = (
                "any_match(__hogql_intersection_rows, __hogql_row -> __hogql_row[1] IS NULL OR __hogql_row[2] IS NULL)"
            )
            result = f"IF(cardinality(__hogql_valid_intervals) = 0 AND {has_null}, NULL, {result})"
        result = f"element_at(transform(ARRAY[{valid_rows}], __hogql_valid_intervals -> {result}), 1)"
        return f"element_at(transform(ARRAY[{rows}], __hogql_intersection_rows -> {result}), 1)"

    def _visit_group_array_insert_at(self, node: ast.Call, *, over: str = "") -> str:
        filtered = node.name.lower().endswith("if")
        if (
            len(node.args) != (3 if filtered else 2)
            or node.params
            or node.distinct
            or node.order_by
            or node.within_group
        ):
            self._invalid_function_arguments(node, f"{node.name} has unsupported arguments in Trino mode.")
        value_type = self._resolve_type(node.args[0])
        position_type = self._resolve_type(node.args[1])
        if value_type is None or not isinstance(position_type, ast.IntegerType):
            self._invalid_function_arguments(
                node, f"{node.name} requires a resolved value and an integer position in Trino mode."
            )
        predicates = [self._visit_predicate(node.args[2])] if filtered else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        predicate_sql = " AND ".join(f"({predicate})" for predicate in predicates)
        value = self.visit(node.args[0])
        position = f"CAST({self.visit(node.args[1])} AS BIGINT)"
        row = f"ROW({value}, {position})"
        aggregate_filter = f" FILTER (WHERE {predicate_sql})" if predicates and not over else ""
        if predicates and over:
            row = f"IF({predicate_sql}, {row}, NULL)"
        rows = f"coalesce(array_agg({row}){aggregate_filter}{over}, ARRAY[])"
        rows = f"filter({rows}, __hogql_row -> __hogql_row[1] IS NOT NULL AND __hogql_row[2] IS NOT NULL)"
        maximum = "coalesce(array_max(transform(__hogql_insert_rows, __hogql_row -> __hogql_row[2])), -1)"
        positions = f"filter(sequence(0, greatest(__hogql_maximum, 0)), __hogql_position -> __hogql_position <= __hogql_maximum)"
        selected = (
            "element_at(transform(filter(__hogql_insert_rows, __hogql_row -> "
            "__hogql_row[2] = __hogql_position), __hogql_row -> __hogql_row[1]), 1)"
        )
        default = self._default_value(replace(value_type, nullable=False), node)
        result = f"transform({positions}, __hogql_position -> coalesce({selected}, {default}))"
        result = (
            f"IF(__hogql_maximum <= 2147483647, {result}, "
            "fail('groupArrayInsertAt position exceeds the Trino array limit'))"
        )
        result = f"element_at(transform(ARRAY[{maximum}], __hogql_maximum -> {result}), 1)"
        return f"element_at(transform(ARRAY[{rows}], __hogql_insert_rows -> {result}), 1)"

    @staticmethod
    def _linear_regression_from_array() -> str:
        state_type = "ROW(n DOUBLE, sx DOUBLE, sy DOUBLE, sxx DOUBLE, sxy DOUBLE)"
        state = (
            f"reduce(__hogql_stat_rows, CAST(ROW(0e0, 0e0, 0e0, 0e0, 0e0) AS {state_type}), "
            "(__hogql_state, __hogql_value) -> CAST(ROW("
            "__hogql_state[1] + 1e0, "
            "__hogql_state[2] + __hogql_value[1], "
            "__hogql_state[3] + __hogql_value[2], "
            "__hogql_state[4] + __hogql_value[1] * __hogql_value[1], "
            "__hogql_state[5] + __hogql_value[1] * __hogql_value[2]"
            f") AS {state_type}), __hogql_state -> __hogql_state)"
        )
        divisor = "__hogql_state[4] * __hogql_state[1] - __hogql_state[2] * __hogql_state[2]"
        slope = (
            f"IF({divisor} = 0, nan(), "
            "(__hogql_state[5] * __hogql_state[1] - __hogql_state[2] * __hogql_state[3]) / "
            f"({divisor}))"
        )
        intercept = (
            f"IF(__hogql_state[1] = 0, nan(), (__hogql_state[3] - __hogql_slope * __hogql_state[2]) / __hogql_state[1])"
        )
        return (
            f"element_at(transform(ARRAY[{state}], __hogql_state -> "
            f"element_at(transform(ARRAY[{slope}], __hogql_slope -> ROW(__hogql_slope, {intercept})), 1)), 1)"
        )

    @staticmethod
    def _moment_statistic_from_array(name: str) -> str:
        state_type = "ROW(n DOUBLE, s1 DOUBLE, s2 DOUBLE, s3 DOUBLE, s4 DOUBLE)"
        state = (
            f"reduce(__hogql_stat_rows, CAST(ROW(0e0, 0e0, 0e0, 0e0, 0e0) AS {state_type}), "
            "(__hogql_state, __hogql_value) -> CAST(ROW("
            "__hogql_state[1] + 1e0, "
            "__hogql_state[2] + __hogql_value, "
            "__hogql_state[3] + power(__hogql_value, 2), "
            "__hogql_state[4] + power(__hogql_value, 3), "
            "__hogql_state[5] + power(__hogql_value, 4)"
            f") AS {state_type}), __hogql_state -> __hogql_state)"
        )
        population = name.startswith("skewpop") or name.startswith("kurtpop")
        variance_denominator = "__hogql_state[1]" if population else "__hogql_state[1] - 1e0"
        variance = (
            "greatest(0e0, (__hogql_state[3] - __hogql_state[2] * __hogql_state[2] / "
            f"__hogql_state[1]) / ({variance_denominator}))"
        )
        moment3 = (
            "(__hogql_state[4] - (3e0 * __hogql_state[3] - "
            "2e0 * __hogql_state[2] * __hogql_state[2] / __hogql_state[1]) * "
            "__hogql_state[2] / __hogql_state[1]) / __hogql_state[1]"
        )
        moment4 = (
            "(__hogql_state[5] - (4e0 * __hogql_state[4] - "
            "(6e0 * __hogql_state[3] - 3e0 * __hogql_state[2] * __hogql_state[2] / "
            "__hogql_state[1]) * __hogql_state[2] / __hogql_state[1]) * "
            "__hogql_state[2] / __hogql_state[1]) / __hogql_state[1]"
        )
        moment = moment3 if name.startswith("skew") else moment4
        exponent = "1.5" if name.startswith("skew") else "2e0"
        statistic = f"IF(__hogql_variance > 0, ({moment}) / power(__hogql_variance, {exponent}), nan())"
        minimum_count = 0 if population else 1
        return (
            f"element_at(transform(ARRAY[{state}], __hogql_state -> "
            f"IF(__hogql_state[1] <= {minimum_count}, nan(), "
            f"element_at(transform(ARRAY[{variance}], __hogql_variance -> {statistic}), 1))), 1)"
        )

    def _visit_exact_quantile(self, node: ast.Call, *, filtered: bool, over: str = "") -> str:
        expected_arguments = 2 if filtered else 1
        median = node.name.lower().startswith("median")
        if node.distinct or node.order_by or node.within_group:
            self._invalid_function_arguments(
                node, f"{node.name} does not support these aggregate modifiers in Trino mode."
            )
        if len(node.args) != expected_arguments or (
            bool(node.params) if median else node.params is None or len(node.params) != 1
        ):
            self._invalid_function_arguments(node, f"{node.name} expects one percentile parameter in Trino mode.")
        percentile = ast.Constant(value=0.5) if median else (node.params or [])[0]
        if (
            not isinstance(percentile, ast.Constant)
            or isinstance(percentile.value, bool)
            or not isinstance(percentile.value, (int, float))
            or not 0 <= percentile.value <= 1
        ):
            self._unsupported(
                "TRINO_EXACT_QUANTILE_PERCENTILE_UNSUPPORTED",
                f"{node.name} requires a constant percentile between 0 and 1 in Trino mode.",
                node,
            )
        value = self.visit(node.args[0])
        predicates = []
        if filtered:
            predicates.append(self._visit_predicate(node.args[1]))
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        if predicates:
            value = f"IF({' AND '.join(f'({predicate})' for predicate in predicates)}, {value}, NULL)"
        return self._exact_quantile_from_array(f"array_agg({value}){over}", str(percentile.value), node)

    def _visit_exact_weighted_median(self, node: ast.Call, *, over: str = "") -> str:
        filtered = node.name.lower().endswith("if")
        if (
            len(node.args) != (3 if filtered else 2)
            or node.params
            or node.distinct
            or node.order_by
            or node.within_group
        ):
            self._invalid_function_arguments(node, f"{node.name} has unsupported arguments in Trino mode.")
        value_type = self._resolve_type(node.args[0])
        weight_type = self._resolve_type(node.args[1])
        if not isinstance(
            value_type, (ast.IntegerType, ast.FloatType, ast.DateType, ast.DateTimeType)
        ) or not isinstance(weight_type, ast.IntegerType):
            self._invalid_function_arguments(
                node, f"{node.name} requires a numeric or date value and an integer weight in Trino mode."
            )
        predicates = [self._visit_predicate(node.args[2])] if filtered else []
        if node.filter_expr is not None:
            predicates.append(self._visit_predicate(node.filter_expr))
        predicate_sql = " AND ".join(f"({predicate})" for predicate in predicates)
        row = f"ROW({self.visit(node.args[0])}, CAST({self.visit(node.args[1])} AS BIGINT))"
        aggregate_filter = f" FILTER (WHERE {predicate_sql})" if predicates and not over else ""
        if predicates and over:
            row = f"IF({predicate_sql}, {row}, NULL)"
        rows = f"coalesce(array_agg({row}){aggregate_filter}{over}, ARRAY[])"
        rows = f"filter({rows}, __hogql_row -> __hogql_row[1] IS NOT NULL AND __hogql_row[2] IS NOT NULL)"
        if isinstance(value_type, ast.FloatType):
            rows = f"filter({rows}, __hogql_row -> NOT is_nan(__hogql_row[1]))"
        ordered = (
            "array_sort(__hogql_weighted_rows, (__hogql_left, __hogql_right) -> "
            "CASE WHEN __hogql_left[1] < __hogql_right[1] THEN -1 "
            "WHEN __hogql_left[1] > __hogql_right[1] THEN 1 ELSE 0 END)"
        )
        weight_state = "ROW(total BIGINT, cumulative ARRAY(BIGINT))"
        cumulative = (
            f"reduce(__hogql_ordered, CAST(ROW(0, ARRAY[]) AS {weight_state}), "
            "(__hogql_state, __hogql_row) -> CAST(ROW("
            "__hogql_state[1] + __hogql_row[2], "
            "concat(__hogql_state[2], ARRAY[__hogql_state[1] + __hogql_row[2]])"
            f") AS {weight_state}), __hogql_state -> __hogql_state)"
        )
        position = (
            "array_position(transform(__hogql_weights[2], __hogql_weight -> "
            "CAST(__hogql_weight AS DOUBLE) >= CAST(__hogql_weights[1] AS DOUBLE) / 2e0), true)"
        )
        selected = f"element_at(__hogql_ordered, {position})[1]"
        default = "nan()" if isinstance(value_type, ast.FloatType) else self._default_value(value_type, node)
        empty = "NULL" if value_type.nullable else default
        result = (
            f"IF(cardinality(__hogql_ordered) = 0, {empty}, "
            f"element_at(transform(ARRAY[{cumulative}], __hogql_weights -> {selected}), 1))"
        )
        result = f"element_at(transform(ARRAY[{ordered}], __hogql_ordered -> {result}), 1)"
        result = (
            "IF(any_match(__hogql_weighted_rows, __hogql_row -> __hogql_row[2] < 0), "
            f"fail('medianExactWeighted requires non-negative weights'), {result})"
        )
        return f"element_at(transform(ARRAY[{rows}], __hogql_weighted_rows -> {result}), 1)"

    def _exact_quantile_from_array(self, values: str, percentile: str, node: ast.Call) -> str:
        value_type = self._resolve_type(node.args[0])
        if not isinstance(value_type, (ast.IntegerType, ast.FloatType, ast.DateType, ast.DateTimeType)):
            self._invalid_function_arguments(node, f"{node.name} requires a numeric or date value in Trino mode.")
        nonnull_values = (
            f"filter(coalesce({values}, ARRAY[]), __hogql_quantile_value -> __hogql_quantile_value IS NOT NULL)"
        )
        sorted_values = "__hogql_quantile_input"
        if isinstance(value_type, ast.FloatType):
            sorted_values = f"filter({sorted_values}, __hogql_quantile_value -> NOT is_nan(__hogql_quantile_value))"
        sorted_values = f"array_sort({sorted_values})"
        default = "nan()" if isinstance(value_type, ast.FloatType) else self._default_value(value_type, node)
        position = (
            "CAST(ceil(0.5 * cardinality(__hogql_quantile_values)) AS BIGINT)"
            if node.name.lower().startswith("medianexactlow")
            else f"least(CAST(floor({percentile} * cardinality(__hogql_quantile_values)) AS BIGINT) + 1, cardinality(__hogql_quantile_values))"
        )
        result = (
            f"element_at(transform(ARRAY[{sorted_values}], __hogql_quantile_values -> "
            f"IF(cardinality(__hogql_quantile_values) = 0, {default}, "
            f"element_at(__hogql_quantile_values, {position}))), 1)"
        )
        if value_type.nullable:
            result = f"IF(cardinality(__hogql_quantile_input) = 0, NULL, {result})"
        return f"element_at(transform(ARRAY[{nonnull_values}], __hogql_quantile_input -> {result}), 1)"

    def _visit_ngram(self, node: ast.Call, *, utf8: bool, case_insensitive: bool, search: bool) -> str:
        binary_args = self._visit_binary_args(node)
        gram_size = 3 if utf8 else 4
        map_key_type = "VARCHAR" if utf8 else "VARBINARY"

        def grams(value: str, label: str) -> str:
            size = f"length({value})"
            count = f"{size} - {gram_size - 1}"
            indexes = f"filter(sequence(1, greatest({count}, 1)), {label}_index -> {label}_index <= {count})"
            return f"transform({indexes}, {label}_index -> substr({value}, {label}_index, {gram_size}))"

        def frequencies(values: str, label: str) -> str:
            return (
                f"reduce({values}, CAST(map(ARRAY[], ARRAY[]) AS MAP({map_key_type}, BIGINT)), "
                f"({label}_counts, {label}_gram) -> map_concat({label}_counts, map(ARRAY[{label}_gram], "
                f"ARRAY[coalesce(element_at({label}_counts, {label}_gram), BIGINT '0') + 1])), {label}_counts -> {label}_counts)"
            )

        left_value = f"CAST({binary_args.left} AS VARCHAR)"
        right_value = f"CAST({binary_args.right} AS VARCHAR)"
        if case_insensitive:
            uppercase = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            lowercase = "abcdefghijklmnopqrstuvwxyz"
            left_value = f"translate({left_value}, '{uppercase}', '{lowercase}')"
            right_value = f"translate({right_value}, '{uppercase}', '{lowercase}')"
        left = left_value if utf8 else f"to_utf8({left_value})"
        right = right_value if utf8 else f"to_utf8({right_value})"
        left_counts = frequencies(grams("__hogql_ngram_args[1]", "__hogql_left"), "__hogql_left")
        right_counts = frequencies(grams("__hogql_ngram_args[2]", "__hogql_right"), "__hogql_right")
        keys = "array_distinct(concat(map_keys(__hogql_ngram_maps[1]), map_keys(__hogql_ngram_maps[2])))"
        left_count = "coalesce(element_at(__hogql_ngram_maps[1], __hogql_ngram_key), BIGINT '0')"
        right_count = "coalesce(element_at(__hogql_ngram_maps[2], __hogql_ngram_key), BIGINT '0')"
        difference = (
            f"reduce({keys}, DOUBLE '0', (__hogql_distance, __hogql_ngram_key) -> "
            f"__hogql_distance + abs({left_count} - {right_count}), __hogql_distance -> __hogql_distance)"
        )
        total = (
            f"reduce({keys}, DOUBLE '0', (__hogql_total, __hogql_ngram_key) -> "
            f"__hogql_total + {left_count} + {right_count}, __hogql_total -> __hogql_total)"
        )
        if search:
            intersection = (
                f"reduce({keys}, DOUBLE '0', (__hogql_overlap, __hogql_ngram_key) -> "
                f"__hogql_overlap + least({left_count}, {right_count}), __hogql_overlap -> __hogql_overlap)"
            )
            right_total = (
                f"reduce(map_values(__hogql_ngram_maps[2]), DOUBLE '0', "
                "(__hogql_total, __hogql_count) -> __hogql_total + __hogql_count, __hogql_total -> __hogql_total)"
            )
            result = f"IF({right_total} = 0, DOUBLE '1', {intersection} / {right_total})"
        else:
            result = f"IF({total} = 0, DOUBLE '0', {difference} / {total})"
        return (
            f"IF({binary_args.left} IS NULL OR {binary_args.right} IS NULL, NULL, "
            f"element_at(transform(ARRAY[ROW({left}, {right})], __hogql_ngram_args -> "
            f"element_at(transform(ARRAY[ROW({left_counts}, {right_counts})], __hogql_ngram_maps -> {result}), 1)), 1))"
        )

    def _visit_format_readable_time_delta(self, node: ast.Call) -> str:
        if len(node.args) not in {1, 2}:
            self._invalid_function_arguments(
                node, "formatReadableTimeDelta expects seconds and an optional maximum unit."
            )
        maximum_unit = "year"
        if len(node.args) == 2:
            unit = node.args[1]
            if not isinstance(unit, ast.Constant) or not isinstance(unit.value, str):
                self._unsupported(
                    "TRINO_TIME_DELTA_UNIT_UNSUPPORTED",
                    "formatReadableTimeDelta requires a constant maximum unit in Trino mode.",
                    node,
                )
            maximum_unit = unit.value.lower().removesuffix("s")
        units = [
            ("year", 365 * 24 * 60 * 60),
            ("month", 30 * 24 * 60 * 60),
            ("day", 24 * 60 * 60),
            ("hour", 60 * 60),
            ("minute", 60),
            ("second", 1),
        ]
        unit_names = [name for name, _ in units]
        if maximum_unit not in unit_names:
            self._unsupported(
                "TRINO_TIME_DELTA_UNIT_UNSUPPORTED",
                f"formatReadableTimeDelta maximum unit '{maximum_unit}' is not supported in Trino mode.",
                node,
            )
        selected = units[unit_names.index(maximum_unit) :]
        components: list[str] = []
        previous_size: int | None = None
        for unit_name, unit_size in selected:
            amount = (
                f"CAST(floor(__hogql_delta / {unit_size}) AS BIGINT)"
                if previous_size is None
                else f"CAST(floor(mod(__hogql_delta, {previous_size}) / {unit_size}) AS BIGINT)"
            )
            components.append(
                f"IF({amount} = 0, NULL, CAST({amount} AS VARCHAR) || ' ' || "
                f"IF({amount} = 1, '{unit_name}', '{unit_name}s'))"
            )
            previous_size = unit_size
        values = f"filter(ARRAY[{', '.join(components)}], __hogql_delta_part -> __hogql_delta_part IS NOT NULL)"
        formatted = (
            "IF(cardinality(__hogql_delta_parts) = 0, '0 seconds', "
            "IF(cardinality(__hogql_delta_parts) = 1, __hogql_delta_parts[1], "
            "array_join(slice(__hogql_delta_parts, 1, cardinality(__hogql_delta_parts) - 1), ', ') || "
            "' and ' || element_at(__hogql_delta_parts, -1)))"
        )
        seconds = self.visit(node.args[0])
        return (
            f"IF({seconds} IS NULL, NULL, element_at(transform(ARRAY[greatest(CAST(floor({seconds}) AS BIGINT), 0)], "
            f"__hogql_delta -> element_at(transform(ARRAY[{values}], __hogql_delta_parts -> {formatted}), 1)), 1))"
        )

    def _visit_json_value(self, node: ast.Call) -> str:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, "JSON_VALUE expects a JSON expression and path in Trino mode.")
        path = node.args[1]
        if not isinstance(path, ast.Constant) or not isinstance(path.value, str):
            self._unsupported(
                "TRINO_JSON_DYNAMIC_PATH_UNSUPPORTED",
                "JSON_VALUE requires a constant path in Trino mode.",
                node,
            )
        if "\0" in path.value:
            self._unsupported(
                "TRINO_JSON_PATH_INVALID",
                "JSON_VALUE path contains an invalid NUL character.",
                node,
            )
        path_value = path.value if path.value.lstrip().startswith(("lax ", "strict ")) else f"lax {path.value}"
        path_literal = "'" + path_value.replace("'", "''") + "'"
        result = f"json_value({self.visit(node.args[0])}, {path_literal})"
        return self._json_default(node, result, "''")

    def _print_table_sql(self, table: "Table") -> str:
        return self._print_table(table)

    def _print_table(self, table: "Table") -> str:
        if isinstance(table, NumbersTable):
            return "UNNEST"
        if isinstance(table, TrinoUnnestTable):
            return table.to_printed_trino(self.context)
        locator = resolve_trino_table_locator(table, self.context)
        if locator is not None:
            table_ref = ".".join(escape_trino_identifier(part) for part in locator)
            if isinstance(table, DirectSQLTable):
                return table.project_allowed_columns(table_ref, escape_trino_identifier)
            return table_ref
        self._unsupported(
            missing_trino_locator_error_code(table),
            f"Table '{table.name or table.__class__.__name__}' has no Trino physical locator.",
        )

    def visit_lambda(self, node: ast.Lambda) -> str:
        identifiers = [self._print_identifier(arg) for arg in node.args]
        if not identifiers:
            self._unsupported(
                "TRINO_LAMBDA_ARGUMENT_REQUIRED", "Lambdas require at least one argument in Trino mode.", node
            )
        arguments = identifiers[0] if len(identifiers) == 1 else f"({', '.join(identifiers)})"
        return f"{arguments} -> {self.visit(node.expr)}"

    def visit_array(self, node: ast.Array) -> str:
        return f"ARRAY[{', '.join(self.visit(expr) for expr in node.exprs)}]"

    def visit_array_access(self, node: ast.ArrayAccess) -> str:
        root: ast.Expr = node.array
        while isinstance(root, ast.ArrayAccess):
            root = root.array
        if isinstance(self._resolve_type(root), ast.StringType) and isinstance(
            self._resolve_type(node.property), ast.StringType
        ):
            parent = self.stack[-2] if len(self.stack) > 1 else None
            function = (
                "json_extract"
                if isinstance(parent, ast.ArrayAccess) and parent.array is node
                else "json_extract_scalar"
            )
            return f"{function}({self.visit(node.array)}, {self._json_path([self._constant_string(node.property)])})"
        return self._visit_element_at(node.array, node.property)

    def _visit_array_element_call(self, node: ast.Call) -> str:
        if len(node.args) != 2:
            self._invalid_function_arguments(node, f"{node.name} expects exactly 2 arguments in Trino mode.")
        return self._visit_element_at(node.args[0], node.args[1])

    def _visit_element_at(self, container: ast.Expr, key: ast.Expr) -> str:
        container_type = self._resolve_type(container)
        printed_container = self.visit(container)
        printed_key = self.visit(key)
        if isinstance(container_type, ast.MapType):
            return self._map_read(container, key, container_type, printed_container, printed_key)
        if not isinstance(container_type, ast.ArrayType):
            return f"element_at({printed_container}, {printed_key})"
        is_literal_index = isinstance(key, ast.Constant) and isinstance(key.value, int)
        item_type = self._read_item_type(container, container_type.item_type)
        default = _array_read_default(item_type) if item_type is not None else None
        if default is None:
            if not is_literal_index:
                printed_key = f"NULLIF({printed_key}, 0)"
            return f"element_at({printed_container}, {printed_key})"
        return self._array_read_with_default(printed_container, printed_key, default, literal_index=is_literal_index)

    def _map_read(
        self, container: ast.Expr, key: ast.Expr, container_type: ast.MapType, printed_map: str, printed_key: str
    ) -> str:
        value_type = self._read_item_type(container, container_type.value_type)
        default = _array_read_default(value_type) if value_type is not None else None
        if default is None:
            return f"element_at({printed_map}, {printed_key})"
        key_prints_once = isinstance(key, ast.Constant) or _PRINTED_IDENTIFIER.fullmatch(printed_key)
        if _PRINTED_IDENTIFIER.fullmatch(printed_map) and key_prints_once:
            return _defaulted_map_read(printed_map, printed_key, default)
        read = _defaulted_map_read(f"{_MAP_READ}[1]", f"{_MAP_READ}[2]", default)
        return f"element_at(transform(ARRAY[ROW({printed_map}, {printed_key})], {_MAP_READ} -> {read}), 1)"

    def _read_item_type(self, container: ast.Expr, item_type: ast.ConstantType | None) -> ast.ConstantType | None:
        while isinstance(container, ast.Alias):
            container = container.expr
        if self._reads_stored_column(container):
            return item_type
        values: Sequence[ast.Expr] | None = None
        if isinstance(container, ast.Call) and container.name.lower() == "mapfromarrays" and len(container.args) == 2:
            values_type = self._resolve_type(container.args[1])
            values_item_type = values_type.item_type if isinstance(values_type, ast.ArrayType) else None
            return self._read_item_type(container.args[1], values_item_type)
        if isinstance(container, ast.Call) and container.name.lower() == "grouparray" and len(container.args) == 1:
            argument_type = self._resolve_type(container.args[0])
            item_type = replace(argument_type, nullable=False) if argument_type is not None else None
            values = container.args
        elif isinstance(container, ast.Call) and container.name.lower() == "map":
            values = container.args[1::2]
            item_type = self._printed_values_type(values, item_type)
        elif isinstance(container, ast.Array):
            values = container.exprs
        if not isinstance(item_type, _RESOLVER_UNSAFE_ITEM_TYPES):
            return item_type
        if values is None or not all(self._prints_resolved_type(value) for value in values):
            return None
        return item_type

    def _printed_values_type(
        self, values: Sequence[ast.Expr], resolver_type: ast.ConstantType | None
    ) -> ast.ConstantType | None:
        value_types = [self._resolve_type(value) for value in values]
        first_type = value_types[0] if value_types else None
        if first_type is None or any(type(value_type) is not type(first_type) for value_type in value_types):
            return None
        nullable = (resolver_type is not None and resolver_type.nullable) or any(
            value_type is not None and value_type.nullable for value_type in value_types
        )
        return replace(first_type, nullable=nullable)

    def _prints_resolved_type(self, node: ast.Expr) -> bool:
        cache: dict[int, tuple[ast.Expr, bool]] = self.__dict__.setdefault("_printed_type_proofs", {})
        cached = cache.get(id(node))
        if cached is not None and cached[0] is node:
            return cached[1]
        proven = self._prints_resolved_type_uncached(node)
        cache[id(node)] = (node, proven)
        return proven

    def _resolver_agrees_with_printer(self, node: ast.Expr) -> bool:
        while isinstance(node, ast.Alias):
            node = node.expr
        resolver_type = node.type.resolve_constant_type(self.context) if node.type is not None else None
        printer_type = self._resolve_type(node)
        if resolver_type is None or printer_type is None:
            return False
        return _type_shape(resolver_type) == _type_shape(printer_type)

    def _prints_resolved_type_uncached(self, node: ast.Expr) -> bool:
        while isinstance(node, ast.Alias):
            node = node.expr
        if _is_null_constant(node):
            return True
        node_type = self._resolve_type(node)
        if node_type is None or isinstance(node_type, _UNPROVEN_VALUE_TYPES):
            return False
        if isinstance(node, _SELF_TYPED_VALUES):
            return True
        if isinstance(node, ast.Field):
            return not isinstance(node_type, _RESOLVER_UNSAFE_ITEM_TYPES) or self._reads_stored_column(node)
        operands = _arithmetic_operands(node)
        if operands is not None:
            return self._prints_resolved_type(operands.left) and self._prints_resolved_type(operands.right)
        if isinstance(node, ast.Call):
            values = _branch_values(node)
            if values is not None:
                return all(self._prints_resolved_type(value) for value in values)
            return all(
                self._prints_resolved_type(argument) and self._resolver_agrees_with_printer(argument)
                for argument in node.args
            )
        if isinstance(node, (ast.Array, ast.Tuple)):
            return all(self._prints_resolved_type(value) for value in node.exprs)
        return False

    def _reads_stored_column(self, node: ast.Expr) -> bool:
        field_type = node.type if isinstance(node, ast.Field) else None
        while isinstance(field_type, ast.FieldAliasType):
            field_type = field_type.type
        if not isinstance(field_type, ast.FieldType):
            return False
        backing_type = self._backing_field_type(field_type)
        return backing_type is not None and isinstance(backing_type.table_type, ast.BaseTableType)

    @staticmethod
    def _array_read_with_default(printed_array: str, printed_index: str, default: str, *, literal_index: bool) -> str:
        if not _PRINTED_IDENTIFIER.fullmatch(printed_array):
            read = _bounds_checked_read(f"{_ARRAY_READ}[1]", f"{_ARRAY_READ}[2]", default, literal_index=literal_index)
            return f"element_at(transform(ARRAY[ROW({printed_array}, {printed_index})], {_ARRAY_READ} -> {read}), 1)"
        if literal_index or _PRINTED_IDENTIFIER.fullmatch(printed_index):
            return _bounds_checked_read(printed_array, printed_index, default, literal_index=literal_index)
        read = _bounds_checked_read(printed_array, _ARRAY_INDEX, default, literal_index=False)
        return f"element_at(transform(ARRAY[{printed_index}], {_ARRAY_INDEX} -> {read}), 1)"

    def _constant_string(self, node: ast.Expr) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        self._unsupported(
            "TRINO_JSON_DYNAMIC_PATH_UNSUPPORTED",
            "String-backed bracket access requires a constant key in Trino mode.",
            node,
        )

    def visit_tuple_access(self, node: ast.TupleAccess) -> str:
        source = self.visit(node.tuple)
        return f"({source})[{node.index}]"

    def visit_positional_ref(self, node: ast.PositionalRef) -> str:
        if not isinstance(node.index, int) or node.index < 1:
            self._unsupported(
                "TRINO_POSITIONAL_REFERENCE_INVALID",
                f"Positional reference must be a positive integer, got {node.index}.",
                node,
            )
        return str(node.index)

    def visit_window_function(self, node: ast.WindowFunction) -> str:
        name = node.name.lower()
        if name == "countdistinct":
            return self._visit_window_count_distinct(node)
        if name in {"laginframe", "leadinframe"}:
            return self._visit_offset_in_frame_function(node)
        if (
            name in TRINO_EXACT_QUANTILES
            or name in TRINO_EXACT_WEIGHTED_MEDIANS
            or name in TRINO_ARRAY_INSERT_AGGREGATES
            or name in TRINO_DELTA_AGGREGATES
            or name in TRINO_AGGREGATE_COMBINATORS
            or name in TRINO_STATISTICAL_AGGREGATES
            or name in TRINO_UNIQUE_ARRAY_AGGREGATES
            or name in TRINO_MOVING_ARRAY_AGGREGATES
            or name in TRINO_INTERSECTION_AGGREGATES
            or name in TRINO_QUANTILES
            or name in {"avgweighted", "avgweightedif"}
        ):
            parametric = name in {"quantileexact", "quantileexactif", "quantiles", "quantilesif"}
            if not parametric and node.args is not None:
                self._unsupported(
                    "TRINO_WINDOW_FUNCTION_PARAMETERS_UNSUPPORTED", f"{node.name} does not accept parameters.", node
                )
            if node.over_expr:
                over = f"({self.visit(node.over_expr)})"
            elif node.over_identifier:
                over = self._print_identifier(node.over_identifier)
            else:
                over = "()"
            aggregate_call = ast.Call(
                name=node.name,
                args=(node.args if parametric else node.exprs) or [],
                params=node.exprs if parametric else None,
            )
            if name in TRINO_AGGREGATE_COMBINATORS:
                return self._visit_aggregate_combinator(aggregate_call, over=f" OVER {over}")
            if name in {"avgweighted", "avgweightedif"}:
                return self._visit_weighted_average(aggregate_call, over=f" OVER {over}")
            if name in TRINO_STATISTICAL_AGGREGATES:
                return self._visit_statistical_aggregate(aggregate_call, over=f" OVER {over}")
            if name in TRINO_UNIQUE_ARRAY_AGGREGATES:
                return self._visit_unique_array_aggregate(aggregate_call, over=f" OVER {over}")
            if name in TRINO_MOVING_ARRAY_AGGREGATES:
                return self._visit_moving_array_aggregate(aggregate_call, over=f" OVER {over}")
            if name in TRINO_INTERSECTION_AGGREGATES:
                return self._visit_max_intersections(aggregate_call, over=f" OVER {over}")
            if name in TRINO_DELTA_AGGREGATES:
                return self._visit_delta_sum(aggregate_call, over=f" OVER {over}")
            if name in TRINO_ARRAY_INSERT_AGGREGATES:
                return self._visit_group_array_insert_at(aggregate_call, over=f" OVER {over}")
            if name in TRINO_EXACT_WEIGHTED_MEDIANS:
                return self._visit_exact_weighted_median(aggregate_call, over=f" OVER {over}")
            if name in TRINO_QUANTILES:
                return self._visit_quantiles(aggregate_call, over=f" OVER {over}")
            return self._visit_exact_quantile(
                aggregate_call,
                filtered=name.endswith("if"),
                over=f" OVER {over}",
            )
        conditional = name in _TRINO_CONDITIONAL_WINDOW_FUNCTIONS or name in {"uniqif", "uniqexactif"}
        exprs = [
            self._visit_predicate(expr) if conditional and index == len(node.exprs or []) - 1 else self.visit(expr)
            for index, expr in enumerate(node.exprs or [])
        ]
        if name in {"quantile", "quantileif"}:
            filtered = name.endswith("if")
            expected_args = 2 if filtered else 1
            if node.args is None or len(node.args) != expected_args or node.exprs is None or len(node.exprs) != 1:
                self._unsupported(
                    "TRINO_WINDOW_FUNCTION_ARGUMENTS_UNSUPPORTED",
                    f"Window function '{node.name}' has unsupported arguments in Trino mode.",
                    node,
                )
            value = self.visit(node.args[0])
            if filtered:
                value = f"IF({self._visit_predicate(node.args[1])}, {value}, NULL)"
            call = f"approx_percentile({value}, {exprs[0]})"
        elif node.args:
            self._unsupported(
                "TRINO_WINDOW_FUNCTION_PARAMETERS_UNSUPPORTED",
                f"Parametric window function '{node.name}' is not supported in Trino mode.",
                node,
            )
        if name in {"quantile", "quantileif"}:
            pass
        elif name in {"uniq", "uniqexact", "uniqif", "uniqexactif"}:
            filtered = name.endswith("if")
            values = exprs[:-1] if filtered else exprs
            if not values or (filtered and len(exprs) < 2):
                self._unsupported(
                    "TRINO_WINDOW_FUNCTION_ARGUMENTS_UNSUPPORTED",
                    f"Window function '{node.name}' requires values{' and a condition' if filtered else ''}.",
                    node,
                )
            value = values[0] if len(values) == 1 else f"ROW({', '.join(values)})"
            if filtered:
                value = f"IF({exprs[-1]}, {value}, NULL)"
            call = f"count(DISTINCT {value})"
        elif name in _TRINO_CONDITIONAL_WINDOW_FUNCTIONS:
            if not exprs:
                self._unsupported(
                    "TRINO_WINDOW_FUNCTION_ARGUMENTS_UNSUPPORTED",
                    f"Window function '{node.name}' requires a condition in Trino mode.",
                    node,
                )
            target = _TRINO_CONDITIONAL_WINDOW_FUNCTIONS[name]
            arguments = exprs[:-1]
            if target == "count" and not arguments:
                call = f"count_if({exprs[-1]})"
            else:
                if len(arguments) != 1:
                    self._unsupported(
                        "TRINO_WINDOW_FUNCTION_ARGUMENTS_UNSUPPORTED",
                        f"Window function '{node.name}' requires one value and one condition in Trino mode.",
                        node,
                    )
                call = f"{target}(IF({exprs[-1]}, {arguments[0]}, NULL))"
        else:
            target = _TRINO_WINDOW_FUNCTION_RENAMES.get(name, name)
            if target not in _TRINO_WINDOW_FUNCTIONS:
                self._unsupported(
                    "TRINO_WINDOW_FUNCTION_UNSUPPORTED",
                    f"Window function '{node.name}' is not supported in Trino mode.",
                    node,
                )
            rendered_arguments = "*" if target == "count" and not exprs else ", ".join(exprs)
            call = f"{target}({rendered_arguments})"

        window_expr = self._window_expression(node)
        target = _TRINO_WINDOW_FUNCTION_RENAMES.get(name, name)
        if target in _TRINO_NO_FRAME_WINDOW_FUNCTIONS and window_expr is not None and window_expr.frame_method:
            self._unsupported(
                "TRINO_WINDOW_FRAME_UNSUPPORTED",
                f"Window function '{node.name}' does not allow an explicit frame in Trino mode.",
                node,
            )
        if target in {"lag", "lead"} and (window_expr is None or not window_expr.order_by):
            self._unsupported(
                "TRINO_WINDOW_ORDER_REQUIRED",
                f"Window function '{node.name}' requires ORDER BY in Trino mode.",
                node,
            )
        framed_ranking = self._visit_framed_ranking_window(call, target, window_expr)
        if framed_ranking is not None:
            return framed_ranking
        if node.over_expr:
            over = f"({self.visit(node.over_expr)})"
        elif node.over_identifier:
            over = self._print_identifier(node.over_identifier)
        else:
            over = "()"
        windowed_call = f"{call} OVER {over}"
        if name in _TRINO_GROUP_ARRAY_FUNCTIONS:
            return trino_group_array(windowed_call)
        return windowed_call

    def _visit_framed_ranking_window(self, call: str, target: str, window_expr: ast.WindowExpr | None) -> str | None:
        if window_expr is None or not window_expr.frame_method or target not in _TRINO_RANKING_WINDOW_FUNCTIONS:
            return None
        if target in _TRINO_PEER_RANKING_WINDOW_FUNCTIONS and window_expr.frame_method == "ROWS":
            call = "row_number()"
        frameless = replace(window_expr, frame_method=None, frame_start=None, frame_end=None)
        return f"{call} OVER ({self.visit(frameless)})"

    @staticmethod
    def _window_frame_boundary_offset(boundary: ast.WindowFrameExpr) -> float | int | None:
        if boundary.frame_type == "CURRENT ROW":
            return 0
        if boundary.frame_value is None:
            if boundary.frame_type == "PRECEDING":
                return float("-inf")
            if boundary.frame_type == "FOLLOWING":
                return float("inf")
            return None
        value = boundary.frame_value
        if isinstance(value, ast.Constant):
            value = value.value
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        if boundary.frame_type == "PRECEDING":
            return -value
        if boundary.frame_type == "FOLLOWING":
            return value
        return None

    def _visit_offset_in_frame_function(self, node: ast.WindowFunction) -> str:
        window_expr = self._window_expression(node)
        if window_expr is None:
            self._unsupported(
                "TRINO_OFFSET_IN_FRAME_UNSUPPORTED",
                f"{node.name} requires a constant offset included by its ROWS frame for Trino lowering.",
                node,
            )
        exprs = node.exprs or []
        offset_expr = exprs[1] if len(exprs) >= 2 else ast.Constant(value=1)
        offset = offset_expr.value if isinstance(offset_expr, ast.Constant) else None
        target_offset = -offset if node.name.lower() == "laginframe" and isinstance(offset, int) else offset
        frame_start = (
            self._window_frame_boundary_offset(window_expr.frame_start) if window_expr.frame_start is not None else None
        )
        frame_end = (
            self._window_frame_boundary_offset(window_expr.frame_end) if window_expr.frame_end is not None else None
        )
        default_lag_frame = (
            window_expr.frame_method is None
            and node.name.lower() == "laginframe"
            and isinstance(offset, int)
            and not isinstance(offset, bool)
            and offset >= 0
        )
        if not default_lag_frame and (
            window_expr.frame_method != "ROWS"
            or isinstance(offset, bool)
            or not isinstance(offset, int)
            or offset < 0
            or frame_start is None
            or frame_end is None
            or target_offset is None
            or not frame_start <= target_offset <= frame_end
        ):
            self._unsupported(
                "TRINO_OFFSET_IN_FRAME_UNSUPPORTED",
                f"{node.name} requires a constant offset included by its ROWS frame for Trino lowering.",
                node,
            )
        if not window_expr.order_by:
            self._unsupported(
                "TRINO_WINDOW_ORDER_REQUIRED",
                f"Window function '{node.name}' requires ORDER BY in Trino mode.",
                node,
            )
        if node.args:
            self._unsupported(
                "TRINO_WINDOW_FUNCTION_PARAMETERS_UNSUPPORTED",
                f"Parametric window function '{node.name}' is not supported in Trino mode.",
                node,
            )
        rendered_exprs = [self.visit(expr) for expr in exprs]
        if not 1 <= len(rendered_exprs) <= 3:
            self._unsupported(
                "TRINO_WINDOW_FUNCTION_ARGUMENTS_UNSUPPORTED",
                f"Window function '{node.name}' expects one to three arguments in Trino mode.",
                node,
            )
        target = "lag" if node.name.lower() == "laginframe" else "lead"
        lowered_window = clone_expr(window_expr)
        lowered_window.frame_method = None
        lowered_window.frame_start = None
        lowered_window.frame_end = None
        return f"{target}({', '.join(rendered_exprs)}) OVER ({self.visit(lowered_window)})"

    def _window_expression(self, node: ast.WindowFunction) -> ast.WindowExpr | None:
        if node.over_expr is not None:
            return node.over_expr
        if node.over_identifier is None:
            return None
        select = self._last_select()
        if select is None or select.window_exprs is None:
            return None
        return select.window_exprs.get(node.over_identifier)

    def _visit_window_count_distinct(self, node: ast.WindowFunction) -> str:
        if node.exprs is None or len(node.exprs) != 1 or node.args:
            self._unsupported(
                "TRINO_WINDOW_FUNCTION_ARGUMENTS_UNSUPPORTED",
                "countDistinct window function expects exactly one argument in Trino mode.",
                node,
            )
        if node.over_expr:
            over = f"({self.visit(node.over_expr)})"
        elif node.over_identifier:
            over = self._print_identifier(node.over_identifier)
        else:
            over = "()"
        value = self._print_identifier("__hogql_count_distinct_value")
        values = f"array_agg({self.visit(node.exprs[0])}) OVER {over}"
        return f"cardinality(array_distinct(filter({values}, {value} -> {value} IS NOT NULL)))"

    def _get_compare_op(self, op: ast.CompareOperationOp, left: str, right: str) -> str:
        if op == ast.CompareOperationOp.ILike:
            return f"(lower({left}) LIKE lower({right}))"
        if op == ast.CompareOperationOp.NotILike:
            return f"(lower({left}) NOT LIKE lower({right}))"
        if op == ast.CompareOperationOp.Regex:
            return f"regexp_like({left}, {right})"
        if op == ast.CompareOperationOp.IRegex:
            return f"regexp_like({left}, '(?i)' || {right})"
        if op == ast.CompareOperationOp.NotRegex:
            return f"(NOT regexp_like({left}, {right}))"
        if op == ast.CompareOperationOp.NotIRegex:
            return f"(NOT regexp_like({left}, '(?i)' || {right}))"
        return super()._get_compare_op(op, left, right)

    def _visit_to_start_of_call(self, node: ast.Call) -> str:
        rendered = super()._visit_to_start_of_call(node)
        if isinstance(self._resolve_type(node), ast.DateType):
            return f"CAST({rendered} AS DATE)"
        return rendered

    def _render_start_of(self, unit: str, arg: str, week_mode: int = 3) -> str:
        if unit == "week" and week_mode in {0, 2, 4, 6, 8}:
            return f"date_add('day', -1, date_trunc('week', date_add('day', 1, {arg})))"
        if unit == "week" and week_mode not in {1, 3, 5, 7, 9}:
            self._unsupported(
                "TRINO_START_OF_WEEK_MODE_UNSUPPORTED",
                f"Unsupported toStartOfWeek mode `{week_mode}` in Trino mode.",
            )
        if unit == "isoyear":
            date = f"CAST({arg} AS DATE)"
            january_fourth = f"CAST(format('%04d-01-04', year_of_week({date})) AS DATE)"
            return f"date_add('day', 1 - day_of_week({january_fourth}), {january_fourth})"
        return f"date_trunc('{unit}', {arg})"

    def _render_minute_bucket(self, arg: str, bucket_size: int) -> str:
        return (
            f"date_add('minute', CAST(floor(minute({arg}) / {bucket_size}) AS BIGINT) * {bucket_size}, "
            f"date_trunc('hour', {arg}))"
        )

    def visit_array_slice(self, node: ast.ArraySlice) -> str:
        start = self.visit(node.start_expr) if node.start_expr is not None else "1"
        if node.end_expr is None:
            length = "2147483647"
        else:
            end = self.visit(node.end_expr)
            length = f"greatest(0, ({end}) - ({start}) + 1)"
        return f"slice({self.visit(node.array)}, {start}, {length})"

    def visit_type_cast(self, node: ast.TypeCast) -> str:
        return f"CAST({self.visit(node.expr)} AS {self._trino_type(node.type_name)})"

    def visit_try_cast(self, node: ast.TryCast) -> str:
        return f"TRY_CAST({self.visit(node.expr)} AS {self._trino_type(node.type_name)})"

    def _trino_type(self, type_name: str) -> str:
        normalized = " ".join(type_name.strip().lower().split())
        target = _TRINO_SIMPLE_TYPES.get(normalized)
        if target is not None:
            return target
        if normalized.startswith("array(") and normalized.endswith(")"):
            return f"ARRAY({self._trino_type(normalized[6:-1])})"
        if normalized.startswith("map(") and normalized.endswith(")"):
            arguments = self._split_type_arguments(normalized[4:-1])
            if len(arguments) == 2:
                return f"MAP({self._trino_type(arguments[0])}, {self._trino_type(arguments[1])})"
        if normalized.startswith("nullable(") and normalized.endswith(")"):
            return self._trino_type(normalized[9:-1])
        match = _TRINO_PARAMETERIZED_TYPE_RE.fullmatch(normalized)
        if match is not None:
            base, parameters = match.groups()
            values = [int(parameter.strip()) for parameter in parameters.split(",")]
            normalized_base = base.lower()
            if normalized_base in {"decimal", "numeric"}:
                precision = values[0]
                scale = values[1] if len(values) == 2 else 0
                if len(values) > 2 or not 1 <= precision <= 38 or not 0 <= scale <= precision:
                    self._unsupported(
                        "TRINO_CAST_TYPE_UNSUPPORTED", f"Type '{type_name}' is not supported in Trino mode."
                    )
                rendered_parameters = str(precision) if len(values) == 1 else f"{precision},{scale}"
                return f"DECIMAL({rendered_parameters})"
            if normalized_base in {"datetime64", "timestamp"}:
                if len(values) != 1 or not 0 <= values[0] <= 12:
                    self._unsupported(
                        "TRINO_CAST_TYPE_UNSUPPORTED", f"Type '{type_name}' is not supported in Trino mode."
                    )
                return f"TIMESTAMP({values[0]})"
            if len(values) != 1 or values[0] < 1:
                self._unsupported("TRINO_CAST_TYPE_UNSUPPORTED", f"Type '{type_name}' is not supported in Trino mode.")
            rendered_base = "CHAR" if normalized_base == "fixedstring" else normalized_base.upper()
            return f"{rendered_base}({values[0]})"
        self._unsupported("TRINO_CAST_TYPE_UNSUPPORTED", f"Type '{type_name}' is not supported in Trino mode.")

    @staticmethod
    def _split_type_arguments(arguments: str) -> list[str]:
        parts: list[str] = []
        depth = 0
        start = 0
        for index, character in enumerate(arguments):
            if character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
            elif character == "," and depth == 0:
                parts.append(arguments[start:index].strip())
                start = index + 1
        parts.append(arguments[start:].strip())
        return parts

    def _unsafe_json_extract_trim_quotes(self, unsafe_field: str, unsafe_args: list[str]) -> str:
        if not unsafe_args:
            return unsafe_field
        if len(unsafe_args) != 1:
            self._unsupported(
                "TRINO_JSON_PROPERTY_NOT_LOWERED",
                "Nested JSON property access must be lowered before Trino printing.",
            )
        return f"json_extract_scalar({unsafe_field}, {unsafe_args[0]})"

    def _json_property_args(self, chain: Iterable[str | int]) -> list[str]:
        return [self._json_path(chain)]

    def _assert_qualify_supported(self) -> None:
        self._unsupported("TRINO_QUALIFY_NOT_LOWERED", "QUALIFY must be lowered before Trino printing.")

    def _assert_with_ties_supported(self) -> None:
        self._unsupported("TRINO_WITH_TIES_NOT_LOWERED", "WITH TIES must be lowered before Trino printing.")

    def visit_cte(self, node: ast.CTE) -> str:
        if node.using_key is not None:
            self._unsupported(
                "TRINO_CTE_MODIFIER_UNSUPPORTED",
                "CTE USING KEY is not supported in Trino mode.",
                node,
            )
        if node.materialized is None:
            return super().visit_cte(node)
        lowered = clone_expr(node, clear_types=False)
        lowered.materialized = None
        return super().visit_cte(lowered)
