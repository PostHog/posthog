"""Check a team's saved source filter and bind it to one record, so that it can read nothing else.

Emission reads warehouse tables with access control bypassed, and a filter is written by a team.
So every node, function and name in a filter is checked against an allowlist before it reaches a query.
"""

from collections.abc import Mapping
from functools import lru_cache
from typing import Any, Final

from pydantic import JsonValue

from posthog.hogql import ast
from posthog.hogql.database.models import DatabaseField, ExpressionField, FieldOrTable
from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.parser import parse_expr
from posthog.hogql.property import property_to_expr
from posthog.hogql.visitor import CloningVisitor, clone_expr

from posthog.dataclasses import frozen
from posthog.models import Team

from products.signals.backend.filter_expression import FilterValidationError

MAX_PROPERTIES: Final = 20
MAX_EXPRESSION_LENGTH: Final = 4096
MAX_KEY_LENGTH: Final = 256
MAX_VALUES: Final = 64
MAX_VALUE_LENGTH: Final = 1024
MAX_NODES: Final = 512
MAX_DEPTH: Final = 32

COLUMN_PROPERTY_TYPE: Final = "data_warehouse"
EXPRESSION_PROPERTY_TYPE: Final = "hogql"

_VALUELESS_OPERATORS: Final = frozenset({"is_set", "is_not_set"})
# The operators the property filter offers for a warehouse column. Each compiles to comparisons and
# scalar calls on that one column.
COLUMN_OPERATORS: Final = _VALUELESS_OPERATORS | frozenset(
    {
        "exact",
        "is_not",
        "icontains",
        "not_icontains",
        "starts_with",
        "not_starts_with",
        "ends_with",
        "not_ends_with",
        "regex",
        "not_regex",
        "gt",
        "gte",
        "lt",
        "lte",
        "is_date_exact",
        "is_date_before",
        "is_date_after",
    }
)

# Scalar functions of one record. A function that reads other data (`matchesAction`, `convertCurrency`),
# calls a model (`embedText`), aggregates, or changes the row count (`arrayJoin`) must stay off this list.
SOURCE_FILTER_FUNCTIONS: Final = (
    "and",
    "or",
    "not",
    "if",
    "multiIf",
    "ifNull",
    "coalesce",
    "nullIf",
    "isNull",
    "isNotNull",
    "equals",
    "notEquals",
    "less",
    "greater",
    "lessOrEquals",
    "greaterOrEquals",
    "in",
    "notIn",
    "like",
    "ilike",
    "notLike",
    "notILike",
    "match",
    "lower",
    "upper",
    "trim",
    "trimLeft",
    "trimRight",
    "length",
    "empty",
    "notEmpty",
    "concat",
    "substring",
    "startsWith",
    "endsWith",
    "position",
    "positionCaseInsensitive",
    "multiSearchAnyCaseInsensitive",
    "replaceAll",
    "replaceOne",
    "replaceRegexpAll",
    "replaceRegexpOne",
    "splitByChar",
    "splitByString",
    "toString",
    "toInt",
    "toFloat",
    "abs",
    "round",
    "floor",
    "ceil",
    "plus",
    "minus",
    "multiply",
    "divide",
    "modulo",
    "JSONExtractString",
    "JSONExtractRaw",
    "JSONExtractInt",
    "JSONExtractFloat",
    "JSONExtractBool",
    "JSONExtractArrayRaw",
    "JSONExtractKeys",
    "JSONHas",
    "JSONLength",
    "JSONType",
    "isValidJSON",
    "has",
    "hasAny",
    "hasAll",
    "indexOf",
    "arrayElement",
    "arrayExists",
    "arrayAll",
    "arrayMap",
    "arrayFilter",
    "arrayCount",
    "arrayStringConcat",
    "now",
    "today",
    "yesterday",
    "toDateTime",
    "toDate",
    "toUnixTimestamp",
    "parseDateTimeBestEffort",
    "dateDiff",
    "dateAdd",
    "dateTrunc",
    "toStartOfDay",
    "toStartOfWeek",
    "toStartOfMonth",
    "toIntervalHour",
    "toIntervalDay",
    "toIntervalWeek",
    "toIntervalMonth",
)
_ALLOWED_FUNCTIONS: Final = frozenset(name.lower() for name in SOURCE_FILTER_FUNCTIONS)

# Exact types, so that a node type added to HogQL later is refused until someone lists it here.
_ALLOWED_NODES: Final[frozenset[type[ast.AST]]] = frozenset(
    {
        ast.Constant,
        ast.Field,
        ast.Not,
        ast.And,
        ast.Or,
        ast.CompareOperation,
        ast.ArithmeticOperation,
        ast.BetweenExpr,
        ast.Tuple,
        ast.Array,
        ast.ArrayAccess,
        ast.TupleAccess,
        ast.Call,
        ast.Lambda,
    }
)
# `IN COHORT` reads person data, and the global variants exist only for subqueries.
_ALLOWED_COMPARISONS: Final = frozenset(
    ast.CompareOperationOp[name]
    for name in (
        "Eq",
        "NotEq",
        "Gt",
        "GtEq",
        "Lt",
        "LtEq",
        "Like",
        "ILike",
        "NotLike",
        "NotILike",
        "In",
        "NotIn",
        "Regex",
        "IRegex",
        "NotRegex",
        "NotIRegex",
    )
)


@frozen
class SourceFilterFields:
    """The names a filter may read on one table."""

    # The select expression of each field the source's emitter reads, by the name the record carries.
    emitter_fields: Mapping[str, ast.Expr]
    # Columns the table stores. Joins and computed fields defined on the table are left out on purpose,
    # because they read other tables.
    columns: frozenset[str]


def _property_error(index: int, code: str, message: str, node: ast.Expr | None = None) -> FilterValidationError:
    return FilterValidationError(code, f"Property {index + 1}: {message}", node)


def _is_scalar(value: object) -> bool:
    if isinstance(value, str):
        return len(value) <= MAX_VALUE_LENGTH
    return isinstance(value, bool | int | float)


def _saved_property(raw: object, index: int) -> dict[str, JsonValue]:
    if not isinstance(raw, dict):
        raise _property_error(index, "property_shape", "A property must be an object.")
    property_type = raw.get("type")
    key = raw.get("key")
    if property_type == EXPRESSION_PROPERTY_TYPE:
        if not isinstance(key, str) or not key.strip():
            raise _property_error(index, "property_shape", "Put a HogQL expression in key.")
        if len(key) > MAX_EXPRESSION_LENGTH:
            raise _property_error(
                index, "expression_limit", f"Use an expression of at most {MAX_EXPRESSION_LENGTH} characters."
            )
        return {"type": EXPRESSION_PROPERTY_TYPE, "key": key}
    if property_type != COLUMN_PROPERTY_TYPE:
        raise _property_error(
            index, "property_type", f"Set type to {COLUMN_PROPERTY_TYPE} or {EXPRESSION_PROPERTY_TYPE}."
        )
    if not isinstance(key, str) or not key or len(key) > MAX_KEY_LENGTH:
        raise _property_error(index, "property_shape", "Put a field name in key.")
    operator = raw.get("operator") or "exact"
    if not isinstance(operator, str) or operator not in COLUMN_OPERATORS:
        raise _property_error(
            index, "property_operator", f"Use one of these operators: {', '.join(sorted(COLUMN_OPERATORS))}."
        )
    if operator in _VALUELESS_OPERATORS:
        return {"type": COLUMN_PROPERTY_TYPE, "key": key, "operator": operator}
    value = raw.get("value")
    values = value if isinstance(value, list) else [value]
    if not values or len(values) > MAX_VALUES or not all(_is_scalar(item) for item in values):
        raise _property_error(
            index,
            "property_value",
            f"Set value to a string, number or boolean, or to a list of up to {MAX_VALUES} of them.",
        )
    return {"type": COLUMN_PROPERTY_TYPE, "key": key, "operator": operator, "value": value}


@frozen
class SavedSourceFilters:
    """The `filters` value of a source config: property filters that a record must all pass."""

    properties: tuple[Mapping[str, JsonValue], ...]

    def to_config(self) -> dict[str, JsonValue]:
        return {"properties": [dict(saved_property) for saved_property in self.properties]}

    @classmethod
    def from_config(cls, raw: object) -> "SavedSourceFilters":
        """Read a value a client sent or the config stores. Keeps only the keys a filter uses."""
        if not isinstance(raw, dict) or set(raw) != {"properties"} or not isinstance(raw["properties"], list):
            raise FilterValidationError("filters_shape", "Send an object with a properties list.")
        properties = raw["properties"]
        if not properties:
            raise FilterValidationError(
                "filters_shape", "Add at least one property, or remove the key to stop filtering."
            )
        if len(properties) > MAX_PROPERTIES:
            raise FilterValidationError("filters_limit", f"Use at most {MAX_PROPERTIES} properties.")
        return cls(
            properties=tuple(_saved_property(raw_property, index) for index, raw_property in enumerate(properties))
        )


@frozen
class BoundSourceFilters:
    # True for a record that passes every property. A result of null counts as not passing.
    matches: ast.Expr
    # One predicate per saved property, in the saved order, for a caller that explains an exclusion.
    conditions: tuple[ast.Expr, ...]
    referenced_fields: frozenset[str]


@lru_cache(maxsize=512)
def _parsed_emitter_fields(select_fields: tuple[str, ...]) -> tuple[tuple[str, ast.Expr], ...]:
    named: list[tuple[str, ast.Expr]] = []
    for select_field in select_fields:
        expr = parse_expr(select_field)
        if isinstance(expr, ast.Alias):
            named.append((expr.alias, expr.expr))
        elif isinstance(expr, ast.Field) and len(expr.chain) == 1:
            named.append((str(expr.chain[0]), expr))
    return tuple(named)


def emitter_fields(select_fields: tuple[str, ...]) -> dict[str, ast.Expr]:
    """The fields an emitter reads, from its config's `fields`: each alias or bare column, with its expression.

    The expressions are shared between calls, so clone one before changing it.
    """
    return dict(_parsed_emitter_fields(select_fields))


def physical_columns(table_fields: Mapping[str, FieldOrTable]) -> frozenset[str]:
    return frozenset(
        name
        for name, field in table_fields.items()
        if isinstance(field, DatabaseField) and not isinstance(field, ExpressionField)
    )


class _LambdaScope(CloningVisitor):
    """Tracks lambda argument names, which read as fields inside a lambda body."""

    def __init__(self) -> None:
        super().__init__(clear_locations=True)
        self._lambda_arguments: list[str] = []

    def visit_lambda(self, node: ast.Lambda) -> ast.Lambda:
        self._lambda_arguments.extend(node.args)
        try:
            return super().visit_lambda(node)
        finally:
            del self._lambda_arguments[len(self._lambda_arguments) - len(node.args) :]

    def _is_lambda_argument(self, node: ast.Field) -> bool:
        return bool(node.chain) and node.chain[0] in self._lambda_arguments


class _EmitterFieldQualifier(_LambdaScope):
    """Clones an emitter's own select expression with its columns read from the source table alias."""

    def __init__(self, source_alias: str) -> None:
        super().__init__()
        self._source_alias = source_alias

    def visit_field(self, node: ast.Field) -> ast.Field:
        if self._is_lambda_argument(node):
            return super().visit_field(node)
        return ast.Field(chain=[self._source_alias, *node.chain])


class _FilterBinder(_LambdaScope):
    """Refuses every node outside the allowlist and points each name at the source table.

    `allowed_functions` is None for an expression that `property_to_expr` built from an operator and a
    value. PostHog chose those calls, so only the names in them come from the team.
    """

    def __init__(
        self, fields: SourceFilterFields, *, source_alias: str, allowed_functions: frozenset[str] | None
    ) -> None:
        super().__init__()
        self._fields = fields
        self._source_alias = source_alias
        self._allowed_functions = allowed_functions
        self._nodes = 0
        self._depth = 0
        self.referenced_fields: set[str] = set()

    def visit(self, node: ast.AST | None) -> Any:
        if node is None:
            return None
        located = node if isinstance(node, ast.Expr) else None
        if type(node) not in _ALLOWED_NODES:
            raise FilterValidationError(
                "unsupported_expression", "This expression form is not supported in filters.", located
            )
        self._nodes += 1
        self._depth += 1
        try:
            if self._nodes > MAX_NODES or self._depth > MAX_DEPTH:
                raise FilterValidationError(
                    "complexity_limit", "Simplify the expression's nesting or number of terms.", located
                )
            return super().visit(node)
        finally:
            self._depth -= 1

    def visit_compare_operation(self, node: ast.CompareOperation) -> ast.Expr:
        if node.op not in _ALLOWED_COMPARISONS:
            raise FilterValidationError("unsupported_operator", "This comparison is not supported in filters.", node)
        return super().visit_compare_operation(node)

    def visit_call(self, node: ast.Call) -> ast.Expr:
        if node.params is not None or node.distinct or node.within_group or node.order_by or node.filter_expr:
            raise FilterValidationError("unsupported_function", "Function modifiers are not supported.", node)
        if self._allowed_functions is not None and node.name.lower() not in self._allowed_functions:
            raise FilterValidationError(
                "unsupported_function", f"The function {node.name} is not available in filters.", node
            )
        return super().visit_call(node)

    def visit_field(self, node: ast.Field) -> ast.Expr:
        if self._is_lambda_argument(node):
            return super().visit_field(node)
        name, path = node.chain[0], node.chain[1:]
        if not isinstance(name, str):
            raise FilterValidationError("unknown_field", "Use a field or column of this source.", node)
        emitter_expr = self._fields.emitter_fields.get(name)
        if emitter_expr is not None:
            self.referenced_fields.add(name)
            if not path:
                return _EmitterFieldQualifier(self._source_alias).visit(emitter_expr)
            # A dotted path reads inside a JSON column, which only a field that is itself a column can be.
            if isinstance(emitter_expr, ast.Field):
                return ast.Field(chain=[self._source_alias, *emitter_expr.chain, *path])
            raise FilterValidationError(
                "unknown_field", f"{name} has no nested keys. Read inside it with a JSON function.", node
            )
        if name in self._fields.columns:
            self.referenced_fields.add(name)
            return ast.Field(chain=[self._source_alias, name, *path])
        raise FilterValidationError("unknown_field", f"{name} is not a field or column of this source.", node)


def _null_fails(predicate: ast.Expr) -> ast.Expr:
    return ast.Call(name="ifNull", args=[predicate, ast.Constant(value=0)])


def bind_source_filters(
    saved: SavedSourceFilters, fields: SourceFilterFields, *, team: Team, source_alias: str
) -> BoundSourceFilters:
    """Turn saved filters into a predicate over the table aliased `source_alias`.

    Raises `FilterValidationError` when a property is not allowed, or reads a name the table lacks.
    """
    conditions: list[ast.Expr] = []
    referenced_fields: set[str] = set()
    for index, saved_property in enumerate(saved.properties):
        is_expression = saved_property["type"] == EXPRESSION_PROPERTY_TYPE
        try:
            # `property_to_expr` rewrites the key of the dict it is given.
            expr = property_to_expr(dict(saved_property), team)
        except (BaseHogQLError, NotImplementedError, RecursionError, TypeError, ValueError) as error:
            code = "syntax" if is_expression else "property_shape"
            message = "Enter a boolean HogQL expression." if is_expression else "This filter cannot be read."
            raise _property_error(index, code, message) from error
        # An incomplete property compiles to a constant, which would let every record pass.
        if not is_expression and isinstance(expr, ast.Constant):
            raise _property_error(index, "property_shape", "This filter is incomplete. Give it a value.")
        binder = _FilterBinder(
            fields, source_alias=source_alias, allowed_functions=_ALLOWED_FUNCTIONS if is_expression else None
        )
        try:
            conditions.append(binder.visit(expr))
        except FilterValidationError as error:
            located = _property_error(index, error.code, str(error))
            located.start, located.end = error.start, error.end
            raise located from error
        referenced_fields |= binder.referenced_fields
    combined = conditions[0] if len(conditions) == 1 else ast.And(exprs=conditions)
    return BoundSourceFilters(
        matches=_null_fails(combined),
        conditions=tuple(_null_fails(clone_expr(condition)) for condition in conditions),
        referenced_fields=frozenset(referenced_fields),
    )
