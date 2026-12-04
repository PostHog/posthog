import sys
import inspect
import dataclasses
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Optional, Union, cast, get_args

import posthog.hogql.resolver_utils as resolver_utils
from posthog.hogql.base import AST, CTE, ConstantType, Expr, Type, UnknownType
from posthog.hogql.constants import ConstantDataType, HogQLQuerySettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.models import (
    DatabaseField,
    ExpressionField,
    FieldOrTable,
    FieldTraverser,
    LazyJoin,
    LazyTable,
    StringArrayDatabaseField,
    StringJSONDatabaseField,
    StructDatabaseField,
    Table,
    UnknownDatabaseField,
    VirtualTable,
)
from posthog.hogql.errors import FIELD_NOT_FOUND_MESSAGE, NotImplementedError, QueryError, ResolutionError

# :NOTE: when you add new AST fields or nodes, add them to CloningVisitor and TraversingVisitor in visitor.py as well.
# :NOTE2: also search for ":TRICKY:" in "resolver.py" when modifying SelectQuery or JoinExpr

# Allowlist for `OrderExpr.order`; the SQL printer interpolates it verbatim. Shared between `__post_init__` and the printer's defense-in-depth check.
VALID_ORDER_DIRECTIONS = ("ASC", "DESC")
VALID_JOIN_CONSTRAINT_TYPES = get_args(Literal["ON", "USING"])
VALID_JOIN_TYPES = frozenset(
    {
        "JOIN",
        "INNER",
        "INNER JOIN",
        "LEFT JOIN",
        "RIGHT JOIN",
        "FULL JOIN",
        "FULL OUTER JOIN",
        "CROSS JOIN",
        "LEFT OUTER JOIN",
        "RIGHT OUTER JOIN",
        "ANY INNER JOIN",
        "ALL INNER JOIN",
        "ASOF INNER JOIN",
        "LEFT SEMI JOIN",
        "LEFT ANTI JOIN",
        "LEFT ANY JOIN",
        "LEFT ALL JOIN",
        "LEFT ASOF JOIN",
        "RIGHT SEMI JOIN",
        "RIGHT ANTI JOIN",
        "RIGHT ANY JOIN",
        "RIGHT ALL JOIN",
        "RIGHT ASOF JOIN",
        "FULL ANY JOIN",
        "FULL ALL JOIN",
        "FULL ASOF JOIN",
        "ASOF FULL JOIN",
        "ASOF LEFT JOIN",
        "ASOF RIGHT JOIN",
        "ASOF ANTI JOIN",
        "ASOF SEMI JOIN",
        "ASOF ANTI LEFT JOIN",
        "ASOF ANTI RIGHT JOIN",
        "ASOF SEMI LEFT JOIN",
        "ASOF SEMI RIGHT JOIN",
        "POSITIONAL JOIN",
        "ANTI JOIN",
        "SEMI JOIN",
    }
)


@dataclass(kw_only=True, slots=True)
class TypeCast(Expr):
    """A type cast expression."""

    expr: Expr
    type_name: str


@dataclass(kw_only=True, slots=True)
class TryCast(Expr):
    """A try-cast expression."""

    expr: Expr
    type_name: str


@dataclass(kw_only=True, slots=True)
class Declaration(AST):
    pass


@dataclass(kw_only=True, slots=True)
class VariableAssignment(Declaration):
    left: Expr
    right: Expr


@dataclass(kw_only=True, slots=True)
class VariableDeclaration(Declaration):
    name: str
    expr: Optional[Expr] = None


@dataclass(kw_only=True, slots=True)
class Statement(Declaration):
    pass


@dataclass(kw_only=True, slots=True)
class ExprStatement(Statement):
    expr: Optional[Expr]


@dataclass(kw_only=True, slots=True)
class ReturnStatement(Statement):
    expr: Optional[Expr]


@dataclass(kw_only=True, slots=True)
class ThrowStatement(Statement):
    expr: Expr


@dataclass(kw_only=True, slots=True)
class TryCatchStatement(Statement):
    try_stmt: Statement
    # var name (e), error type (RetryError), stmt ({})  # (e: RetryError) {}
    catches: list[tuple[Optional[str], Optional[str], Statement]]
    finally_stmt: Optional[Statement] = None


@dataclass(kw_only=True, slots=True)
class IfStatement(Statement):
    expr: Expr
    then: Statement
    else_: Optional[Statement] = None


@dataclass(kw_only=True, slots=True)
class WhileStatement(Statement):
    expr: Expr
    body: Statement


@dataclass(kw_only=True, slots=True)
class ForStatement(Statement):
    initializer: Optional[VariableDeclaration | VariableAssignment | Expr]
    condition: Optional[Expr]
    increment: Optional[Expr]
    body: Statement


@dataclass(kw_only=True, slots=True)
class ForInStatement(Statement):
    keyVar: Optional[str]
    valueVar: str
    expr: Expr
    body: Statement


@dataclass(kw_only=True, slots=True)
class Function(Statement):
    name: str
    params: list[str]
    body: Statement


@dataclass(kw_only=True, slots=True)
class Block(Statement):
    declarations: list[Declaration]


@dataclass(kw_only=True, slots=True)
class Program(AST):
    declarations: list[Declaration]


@dataclass(kw_only=True, slots=True, frozen=False)
class FieldAliasType(Type):
    alias: str
    type: Type
    # The type the alias projects when a property conversion changes it.
    # `type` keeps the original PropertyType because property lowering still reads it.
    constant_type: Optional[ConstantType] = None
    cte_source_field: DatabaseField | None = field(default=None, init=False, compare=False, repr=False)

    def get_child(self, name: str, context: HogQLContext) -> Type:
        return self.type.get_child(name, context)

    def has_child(self, name: str, context: HogQLContext) -> bool:
        return self.type.has_child(name, context)

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        if self.constant_type is not None:
            return self.constant_type
        return self.type.resolve_constant_type(context)

    def resolve_database_field(self, context: HogQLContext):
        if isinstance(self.type, FieldType):
            return self.type.resolve_database_field(context)
        if isinstance(self.type, PropertyType):
            return self.type.field_type.resolve_database_field(context)
        raise NotImplementedError("FieldAliasType.resolve_database_field not implemented")

    def resolve_table_type(self, context: HogQLContext):
        if isinstance(self.type, FieldType):
            return self.type.table_type
        if isinstance(self.type, PropertyType):
            return self.type.field_type.table_type
        raise NotImplementedError("FieldAliasType.resolve_table_type not implemented")


@dataclass(kw_only=True, slots=True, frozen=False)
class ArrayJoinAliasType(FieldAliasType):
    """An ARRAY JOIN alias holds one item of its array expression, not the whole array."""

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        constant_type = self.type.resolve_constant_type(context)
        if isinstance(constant_type, ArrayType):
            return constant_type.item_type
        if isinstance(constant_type, StringArrayType):
            return StringType(nullable=False)
        return UnknownType()


@dataclass(kw_only=True, slots=True, frozen=False)
class BaseTableType(Type):
    def resolve_database_table(self, context: HogQLContext) -> Table:
        raise NotImplementedError("BaseTableType.resolve_database_table not overridden")

    def has_child(self, name: str, context: HogQLContext) -> bool:
        return self.resolve_database_table(context).has_field(name)

    def get_child(self, name: str, context: HogQLContext) -> Type:
        if name == "*":
            return AsteriskType(table_type=self)
        if self.has_child(name, context):
            field = self.resolve_database_table(context).get_field(name)
            if isinstance(field, LazyJoin):
                return LazyJoinType(table_type=self, field=name, lazy_join=field)
            if isinstance(field, LazyTable):
                return LazyTableType(table=field)
            if isinstance(field, FieldTraverser):
                return FieldTraverserType(table_type=self, chain=field.chain)
            if isinstance(field, VirtualTable):
                return VirtualTableType(table_type=self, field=name, virtual_table=field)
            if isinstance(field, ExpressionField):
                return ExpressionFieldType(
                    table_type=self, name=name, expr=field.expr, isolate_scope=field.isolate_scope or False
                )
            return FieldType(name=name, table_type=self)

        raise QueryError(f"{FIELD_NOT_FOUND_MESSAGE}: {name}")


TableOrSelectType = Union[BaseTableType, "SelectSetQueryType", "SelectQueryType", "SelectQueryAliasType"]


@dataclass(kw_only=True, slots=True)
class TableType(BaseTableType):
    table: Table

    def resolve_database_table(self, context: HogQLContext) -> Table:
        return self.table


@dataclass(kw_only=True, slots=True)
class LazyJoinType(BaseTableType):
    table_type: TableOrSelectType
    field: str
    lazy_join: LazyJoin

    def resolve_database_table(self, context: HogQLContext) -> Table:
        return self.lazy_join.resolve_table(context)

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        return self.get_child(self.field, context).resolve_constant_type(context)


@dataclass(kw_only=True, slots=True)
class LazyTableType(BaseTableType):
    table: LazyTable

    def resolve_database_table(self, context: HogQLContext) -> Table:
        return self.table


@dataclass(kw_only=True, slots=True)
class TableAliasType(BaseTableType):
    alias: str
    table_type: TableType | LazyTableType

    def resolve_database_table(self, context: HogQLContext) -> Table | LazyTable:
        return self.table_type.table


@dataclass(kw_only=True, slots=True)
class ColumnAliasedTableType(BaseTableType):
    """Table binding with renamed columns, e.g. ``FROM events AS e(a, b, c)``.

    ``alias_to_original`` maps visible (aliased) column names to the
    underlying database column names.  Resolution uses the aliased names;
    the printer decides which name to emit based on dialect.
    """

    alias: str
    table_type: TableType | LazyTableType
    alias_to_original: dict[str, str]

    def resolve_database_table(self, context: HogQLContext) -> Table | LazyTable:
        return self.table_type.table

    def has_child(self, name: str, context: HogQLContext) -> bool:
        if name == "*":
            return True
        original = self.alias_to_original.get(name)
        if original is None:
            return False
        return self.table_type.has_child(original, context)

    def get_child(self, name: str, context: HogQLContext) -> "Type":
        if name == "*":
            return AsteriskType(table_type=self)
        original = self.alias_to_original.get(name)
        if original is None:
            raise QueryError(f"Field not found: {name}")
        # Delegate to the underlying table using the original column name,
        # but keep *this* type as the table_type so the printer can detect
        # the column-alias context.
        child = self.table_type.get_child(original, context)
        if isinstance(child, FieldType):
            return FieldType(name=name, table_type=self)
        if isinstance(child, ExpressionFieldType):
            # Expression fields contain HogQL referencing original column names.
            # Force isolate_scope so the expression resolves against the
            # original table rather than the aliased scope.
            return ExpressionFieldType(
                table_type=child.table_type,
                name=child.name,
                expr=child.expr,
                isolate_scope=True,
            )
        return child


@dataclass(kw_only=True, slots=True)
class VirtualTableType(BaseTableType):
    table_type: TableOrSelectType
    field: str
    virtual_table: VirtualTable

    def resolve_database_table(self, context: HogQLContext) -> Table:
        return self.virtual_table

    def has_child(self, name: str, context: HogQLContext) -> bool:
        return self.virtual_table.has_field(name)

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        return self.get_child(self.field, context).resolve_constant_type(context)


@dataclass(frozen=False, kw_only=True, slots=True)
class SelectQueryType(Type):
    """Type and new enclosed scope for a select query. Contains information about all tables and columns in the query."""

    # all aliases a select query has access to in its scope
    aliases: dict[str, FieldAliasType] = field(default_factory=dict)
    # all types a select query exports
    columns: dict[str, Type] = field(default_factory=dict)
    # all from and join, tables and subqueries with aliases
    tables: dict[str, TableOrSelectType] = field(default_factory=dict)
    ctes: dict[str, CTE] = field(default_factory=dict)
    # all from and join subqueries without aliases
    anonymous_tables: list[Union["SelectQueryType", "SelectSetQueryType"]] = field(default_factory=list)
    # the parent select query, if this is a lambda
    parent: Optional[Union["SelectQueryType", "SelectSetQueryType"]] = None
    # whether this type is related to a lambda scope
    is_lambda_type: bool = False

    implicit_table_aliases: set[str] | None = field(default=None, compare=False, repr=False)

    def register_implicit_table_alias(self, alias: str) -> str:
        if self.implicit_table_aliases is None:
            self.implicit_table_aliases = set()
        self.implicit_table_aliases.add(alias)
        return alias

    def get_alias_for_table_type(self, table_type: TableOrSelectType) -> Optional[str]:
        for key, value in self.tables.items():
            if value == table_type:
                return key
        return None

    def get_child(self, name: str, context: HogQLContext) -> Type:
        if name == "*":
            return AsteriskType(table_type=self)
        if name in self.columns:
            return FieldType(name=name, table_type=self)
        raise QueryError(f"Column not found: {name}")

    def has_child(self, name: str, context: HogQLContext) -> bool:
        return name in self.columns

    def resolve_column_constant_type(self, name: str, context: HogQLContext) -> ConstantType:
        field = self.columns.get(name)
        if field is None:
            raise QueryError(f"Constant type cant be resolved: {name}")

        return field.resolve_constant_type(context)

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        # Used for scalar subqueries (single-column SELECT) and ast.Lambda nodes.
        if not self.is_lambda_type and len(self.columns) == 1:
            return dataclasses.replace(next(iter(self.columns.values())).resolve_constant_type(context), nullable=True)
        return UnknownType()


@dataclass(kw_only=True, slots=True, frozen=False)
class SelectSetQueryType(Type):
    types: list[Union["SelectQueryType", "SelectSetQueryType"]]
    columns: dict[str, Type] = field(default_factory=dict)

    def get_alias_for_table_type(self, table_type: TableOrSelectType) -> Optional[str]:
        return self.types[0].get_alias_for_table_type(table_type)

    def get_child(self, name: str, context: HogQLContext) -> Type:
        if name in self.columns:
            return FieldType(name=name, table_type=self)
        return self.types[0].get_child(name, context)

    def has_child(self, name: str, context: HogQLContext) -> bool:
        if name in self.columns:
            return True
        return self.types[0].has_child(name, context)

    def resolve_column_constant_type(self, name: str, context: HogQLContext) -> ConstantType:
        if name in self.columns:
            return self.columns[name].resolve_constant_type(context)
        return self.types[0].resolve_column_constant_type(name, context)

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        if self.columns:
            first_column = next(iter(self.columns.values()))
            return dataclasses.replace(first_column.resolve_constant_type(context), nullable=True)
        return self.types[0].resolve_constant_type(context)


@dataclass(kw_only=True, slots=True, frozen=False)
class SelectViewType(BaseTableType):
    view_name: str
    alias: str
    table: Table | None = None
    select_query_type: SelectQueryType | SelectSetQueryType

    def has_child(self, name: str, context: HogQLContext) -> bool:
        try:
            self.resolve_database_table(context).get_field(name)
            return True
        except:
            return False

    def resolve_database_table(self, context: HogQLContext) -> Table:
        if self.table is not None:
            return self.table
        if context.database is None:
            raise ResolutionError("Database must be set for queries with views")
        return context.database.get_table(self.view_name)

    def resolve_column_constant_type(self, name: str, context: HogQLContext) -> ConstantType:
        field = self.resolve_database_table(context).get_field(name)
        base_type: ConstantType = field.get_constant_type() if isinstance(field, DatabaseField) else UnknownType()
        if name in self.select_query_type.columns or (
            isinstance(self.select_query_type, SelectSetQueryType) and self.select_query_type.has_child(name, context)
        ):
            resolved = self.select_query_type.resolve_column_constant_type(name, context)
            if isinstance(resolved, ArrayType) and isinstance(resolved.item_type, EnumType):
                return resolved
        return base_type


@dataclass(kw_only=True, slots=True, frozen=False)
class CTETableType(BaseTableType):
    name: str
    select_query_type: SelectQueryType | SelectSetQueryType

    def has_child(self, name: str, context: HogQLContext) -> bool:
        try:
            self.resolve_database_table(context).get_field(name)
            return True
        except Exception:
            return False

    def resolve_database_table(self, context: HogQLContext) -> Table:
        return resolver_utils.resolve_cte_database_table(self.select_query_type, context)

    def resolve_column_constant_type(self, name: str, context: HogQLContext) -> ConstantType:
        field = self.resolve_database_table(context).get_field(name)
        if isinstance(field, UnknownDatabaseField):
            return self.select_query_type.resolve_column_constant_type(name, context)
        if isinstance(field, DatabaseField):
            return field.get_constant_type()
        return UnknownType()


@dataclass(kw_only=True, slots=True)
class CTETableAliasType(BaseTableType):
    alias: str
    cte_table_type: CTETableType

    def resolve_database_table(self, context: HogQLContext) -> Table:
        return self.cte_table_type.resolve_database_table(context)

    def resolve_column_constant_type(self, name: str, context: HogQLContext) -> ConstantType:
        return self.cte_table_type.resolve_column_constant_type(name, context)


@dataclass(kw_only=True, slots=True, frozen=False)
class SelectQueryAliasType(Type):
    alias: str
    select_query_type: SelectQueryType | SelectSetQueryType
    # The lazy table that this subquery stands for, when lazy table resolution built it.
    lazy_table: Optional[LazyTable] = field(default=None, repr=False, compare=False)

    def get_child(self, name: str, context: HogQLContext) -> Type:
        if name == "*":
            return AsteriskType(table_type=self)
        if self.select_query_type.has_child(name, context):
            return FieldType(name=name, table_type=self)

        raise ResolutionError(f"Field {name} not found on query with alias {self.alias}")

    def has_child(self, name: str, context: HogQLContext) -> bool:
        return self.select_query_type.has_child(name, context)

    def resolve_column_constant_type(self, name: str, context: HogQLContext) -> ConstantType:
        return self.select_query_type.resolve_column_constant_type(name, context)


@dataclass(kw_only=True, slots=True)
class IntegerType(ConstantType):
    data_type: ConstantDataType = field(default="int", init=False)

    def print_type(self) -> str:
        return "Integer"


@dataclass(kw_only=True, slots=True)
class DecimalType(ConstantType):
    data_type: ConstantDataType = field(default="unknown", init=False)

    def print_type(self) -> str:
        return "Decimal"


@dataclass(kw_only=True, slots=True)
class FloatType(ConstantType):
    data_type: ConstantDataType = field(default="float", init=False)

    def print_type(self) -> str:
        return "Float"


@dataclass(kw_only=True, slots=True)
class StringType(ConstantType):
    data_type: ConstantDataType = field(default="str", init=False)

    def print_type(self) -> str:
        return "String"


@dataclass(kw_only=True, slots=True)
class StringJSONType(StringType):
    def print_type(self) -> str:
        return "JSON"


@dataclass(kw_only=True, slots=True)
class StringArrayType(StringType):
    def print_type(self) -> str:
        return "Array"


@dataclass(kw_only=True, slots=True, frozen=False)
class EnumType(StringType):
    """ClickHouse Enum value whose default 0 may not be a valid member."""


@dataclass(kw_only=True, slots=True)
class StringLiteralType(StringType):
    """Matches only specific constant string values"""

    values: frozenset[str] = field(default_factory=frozenset)


@dataclass(kw_only=True, slots=True)
class BooleanType(ConstantType):
    data_type: ConstantDataType = field(default="bool", init=False)

    def print_type(self) -> str:
        return "Boolean"


@dataclass(kw_only=True, slots=True)
class DateType(ConstantType):
    data_type: ConstantDataType = field(default="date", init=False)

    def print_type(self) -> str:
        return "Date"


@dataclass(kw_only=True, slots=True)
class DateTimeType(ConstantType):
    data_type: ConstantDataType = field(default="datetime", init=False)

    def print_type(self) -> str:
        return "DateTime"


@dataclass(kw_only=True, slots=True)
class IntervalType(ConstantType):
    data_type: ConstantDataType = field(default="unknown", init=False)

    def print_type(self) -> str:
        return "IntervalType"


@dataclass(kw_only=True, slots=True)
class UUIDType(ConstantType):
    data_type: ConstantDataType = field(default="uuid", init=False)

    def print_type(self) -> str:
        return "UUID"


@dataclass(kw_only=True, slots=True)
class ArrayType(ConstantType):
    data_type: ConstantDataType = field(default="array", init=False)
    item_type: ConstantType = field(default_factory=UnknownType)

    def print_type(self) -> str:
        return "Array"


@dataclass(kw_only=True, slots=True)
class TupleType(ConstantType):
    data_type: ConstantDataType = field(default="tuple", init=False)
    item_types: list[ConstantType]
    field_names: list[str | None] = field(default_factory=list)
    repeat: bool = False

    def print_type(self) -> str:
        return "Tuple"


@dataclass(kw_only=True, slots=True)
class AggregateStateType(ConstantType):
    data_type: ConstantDataType = field(default="unknown", init=False)
    wrapped_type: ConstantType = field(default_factory=UnknownType)

    def print_type(self) -> str:
        return "AggregateState"


@dataclass(kw_only=True, slots=True)
class MapType(ConstantType):
    data_type: ConstantDataType = field(default="map", init=False)
    key_type: ConstantType = field(default_factory=UnknownType)
    value_type: ConstantType = field(default_factory=UnknownType)

    def print_type(self) -> str:
        return "Map"


@dataclass(kw_only=True, slots=True)
class CallType(Type):
    name: str
    arg_types: list[ConstantType]
    param_types: Optional[list[ConstantType]] = None
    return_type: ConstantType

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        return self.return_type


@dataclass(kw_only=True, slots=True)
class AsteriskType(Type):
    table_type: TableOrSelectType

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        return UnknownType()


@dataclass(kw_only=True, slots=True)
class FieldTraverserType(Type):
    chain: list[str | int]
    table_type: TableOrSelectType

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        return UnknownType()


@dataclass(kw_only=True, slots=True)
class ExpressionFieldType(Type):
    name: str
    expr: Expr
    table_type: TableOrSelectType
    # Pushes the parent table type to the scope when resolving any child fields
    isolate_scope: bool = False

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        if self.expr.type is not None:
            return self.expr.type.resolve_constant_type(context)
        return UnknownType()


@dataclass(kw_only=True, slots=True, frozen=False)
class FieldType(Type):
    name: str
    table_type: TableOrSelectType

    def resolve_database_field(self, context: HogQLContext) -> Optional[FieldOrTable]:
        if isinstance(self.table_type, BaseTableType):
            table = self.table_type.resolve_database_table(context)
            if table is not None:
                field_name = self.name
                # Map aliased name back to the original DB column name
                if isinstance(self.table_type, ColumnAliasedTableType):
                    field_name = self.table_type.alias_to_original.get(field_name, field_name)
                return table.get_field(field_name)
        return None

    def is_nullable(self, context: HogQLContext) -> bool:
        database_field = self.resolve_database_field(context)
        if isinstance(database_field, DatabaseField):
            return bool(database_field.nullable)
        return True

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        if not isinstance(self.table_type, BaseTableType) or isinstance(
            self.table_type, (CTETableType, CTETableAliasType, SelectViewType)
        ):
            return self.table_type.resolve_column_constant_type(self.name, context)

        table: Table = self.table_type.resolve_database_table(context)

        field_name = self.name
        if isinstance(self.table_type, ColumnAliasedTableType):
            field_name = self.table_type.alias_to_original.get(field_name, field_name)
        database_field = table.get_field(field_name)
        if isinstance(database_field, DatabaseField):
            return database_field.get_constant_type()

        raise NotImplementedError(
            f"FieldType.resolve_constant_type, for BaseTableType: unknown database_field type: {str(database_field.__class__)}"
        )

    def get_child(self, name: str | int, context: HogQLContext) -> Type:
        database_field = self.resolve_database_field(context)
        if database_field is None:
            # For non-BaseTableType (e.g. subquery aliases), check the constant type
            # to determine if this field supports property access (JSON / array).
            constant_type = self.resolve_constant_type(context)
            if isinstance(constant_type, (StringJSONType, StringArrayType)) or (
                isinstance(constant_type, ArrayType) and isinstance(constant_type.item_type, EnumType)
            ):
                return PropertyType(chain=[name], field_type=self)
            raise ResolutionError(f'Can not access property "{name}" on field "{self.name}".')
        if isinstance(database_field, StringJSONDatabaseField):
            return PropertyType(chain=[name], field_type=self)
        if isinstance(database_field, StringArrayDatabaseField):
            return PropertyType(chain=[name], field_type=self)
        if isinstance(database_field, StructDatabaseField):
            return PropertyType(chain=[name], field_type=self)

        raise ResolutionError(
            f'Can not access property "{name}" on field "{self.name}" of type: {type(database_field).__name__}'
        )

    def resolve_table_type(self, context: HogQLContext):
        return self.table_type


@dataclass(kw_only=True, slots=True)
class UnresolvedFieldType(Type):
    name: str

    def get_child(self, name: str | int, context: HogQLContext) -> Type:
        raise QueryError(f"Unable to resolve field: {self.name}")

    def has_child(self, name: str | int, context: HogQLContext) -> bool:
        return False

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        return UnknownType()


@dataclass(kw_only=True, slots=True, frozen=False)
class PropertyType(Type):
    chain: list[str | int]
    field_type: FieldType

    # The read yields the property's JSON text, as the document holds it, so no property-type conversion applies.
    as_json: bool = False

    # The property has been moved into a field we query from a joined subquery
    joined_subquery: Optional[SelectQueryAliasType] = field(default=None, init=False)
    joined_subquery_field_name: Optional[str] = field(default=None, init=False)
    # That field holds the property's JSON text, serialized inside the subquery, so the printer must not serialize it again.
    joined_subquery_json_text: bool = field(default=False, init=False)

    def get_child(self, name: str | int, context: HogQLContext) -> Type:
        return PropertyType(chain=[*self.chain, name], field_type=self.field_type)

    def has_child(self, name: str | int, context: HogQLContext) -> bool:
        return True

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        if self.joined_subquery is not None and self.joined_subquery_field_name is not None:
            return self.joined_subquery.resolve_column_constant_type(self.joined_subquery_field_name, context)
        if self.as_json:
            return StringType(nullable=True)

        database_field = self.field_type.resolve_database_field(context)
        if isinstance(database_field, StructDatabaseField):
            nested_field: DatabaseField = database_field
            nullable = self.field_type.resolve_constant_type(context).nullable

            for link in self.chain:
                if not isinstance(nested_field, StructDatabaseField):
                    return UnknownType(nullable=True)

                child_field = nested_field.fields.get(str(link))
                if child_field is None:
                    return UnknownType(nullable=True)

                nullable = nullable or child_field.is_nullable()
                nested_field = child_field

            constant_type = nested_field.get_constant_type()
            constant_type.nullable = nullable
            return constant_type

        metadata_type = self._metadata_constant_type(context)
        if metadata_type is not None:
            return metadata_type

        # PropertyTypes are always nullable
        return dataclasses.replace(self.field_type.resolve_constant_type(context), nullable=True)

    def _metadata_constant_type(self, context: HogQLContext) -> ConstantType | None:
        from posthog.hogql.property_planner import (
            metadata_constant_type,  # noqa: PLC0415 — property_planner imports ast; deferring breaks the cycle
        )

        return metadata_constant_type(self, context)


@dataclass(kw_only=True, slots=True)
class LambdaArgumentType(Type):
    name: str
    constant_type: Optional[ConstantType] = None

    def resolve_constant_type(self, context: HogQLContext) -> ConstantType:
        if self.constant_type is None:
            return UnknownType()
        return dataclasses.replace(self.constant_type)


@dataclass(kw_only=True, slots=True)
class Alias(Expr):
    alias: str
    expr: Expr
    """
    Aliases are "hidden" if they're automatically created by HogQL when abstracting fields.
    E.g. "events.timestamp" gets turned into a "toTimeZone(events.timestamp, 'UTC') AS timestamp".
    Hidden aliases are printed only when printing the columns of a SELECT query in the ClickHouse dialect.
    """
    hidden: bool = False
    from_asterisk: bool = False


class ArithmeticOperationOp(StrEnum):
    Add = "+"
    Sub = "-"
    Mult = "*"
    Div = "/"
    Mod = "%"


@dataclass(kw_only=True, slots=True)
class ArithmeticOperation(Expr):
    left: Expr
    right: Expr
    op: ArithmeticOperationOp


@dataclass(kw_only=True, slots=True)
class And(Expr):
    type: Optional[ConstantType] = None
    exprs: list[Expr]


@dataclass(kw_only=True, slots=True)
class Or(Expr):
    exprs: list[Expr]
    type: Optional[ConstantType] = None


class CompareOperationOp(StrEnum):
    Eq = "=="
    NotEq = "!="
    Gt = ">"
    GtEq = ">="
    Lt = "<"
    LtEq = "<="
    Like = "like"
    ILike = "ilike"
    NotLike = "not like"
    NotILike = "not ilike"
    In = "in"
    GlobalIn = "global in"
    NotIn = "not in"
    GlobalNotIn = "global not in"
    InCohort = "in cohort"
    NotInCohort = "not in cohort"
    Regex = "=~"
    IRegex = "=~*"
    NotRegex = "!~"
    NotIRegex = "!~*"


NEGATED_COMPARE_OPS: list[CompareOperationOp] = [
    CompareOperationOp.NotEq,
    CompareOperationOp.NotLike,
    CompareOperationOp.NotILike,
    CompareOperationOp.NotIn,
    CompareOperationOp.GlobalNotIn,
    CompareOperationOp.NotInCohort,
    CompareOperationOp.NotRegex,
    CompareOperationOp.NotIRegex,
]


@dataclass(kw_only=True, slots=True)
class CompareOperation(Expr):
    left: Expr
    right: Expr
    op: CompareOperationOp
    type: Optional[ConstantType] = None
    is_null_comparison_style: Optional[bool] = None


@dataclass(kw_only=True, slots=True)
class Not(Expr):
    expr: Expr
    type: Optional[ConstantType] = None


@dataclass(kw_only=True, slots=True)
class IsDistinctFrom(Expr):
    left: Expr
    right: Expr
    negated: bool = False


@dataclass(kw_only=True, slots=True)
class BetweenExpr(Expr):
    expr: Expr
    low: Expr
    high: Expr
    negated: bool = False
    type: Optional[ConstantType] = None


@dataclass(kw_only=True, slots=True)
class WithFillExpr(Expr):
    from_value: Optional[Expr] = None
    to_value: Optional[Expr] = None
    step_value: Optional[Expr] = None


@dataclass(kw_only=True, slots=True)
class InterpolateExpr(Expr):
    expr: Expr
    value: Optional[Expr] = None


@dataclass(kw_only=True, slots=True)
class OrderExpr(Expr):
    expr: Expr
    order: Literal["ASC", "DESC"] = "ASC"
    with_fill: Optional[WithFillExpr] = None

    def __post_init__(self):
        if self.order not in VALID_ORDER_DIRECTIONS:
            raise ValueError(f"Invalid order direction: {self.order}")


@dataclass(kw_only=True, slots=True)
class ArrayAccess(Expr):
    array: Expr
    property: Expr
    nullish: bool = False


@dataclass(kw_only=True, slots=True)
class ArraySlice(Expr):
    array: Expr
    start_expr: Optional[Expr] = None
    end_expr: Optional[Expr] = None


@dataclass(kw_only=True, slots=True)
class Array(Expr):
    exprs: list[Expr]


@dataclass(kw_only=True, slots=True)
class Dict(Expr):
    items: list[tuple[Expr, Expr]]


@dataclass(kw_only=True, slots=True)
class TupleAccess(Expr):
    tuple: Expr
    index: int
    nullish: bool = False


@dataclass(kw_only=True, slots=True)
class Tuple(Expr):
    exprs: list[Expr]


@dataclass(frozen=False, kw_only=True, slots=True)
class PropertyAccess(Expr):
    """The lowered form of a `properties.X` read: "read this key path from this properties field."

    The properties field is treated as an abstract key-value document — how the value is physically served (raw JSON
    extract, materialized column, property-group map) is decided by later passes, never encoded in this node.

    This is what a blob property read becomes after logical lowering. The contrast that matters is with
    `PropertyType`, the read's *type* before lowering. A `PropertyType` means "this is an unresolved property — nobody has
    turned it into anything concrete yet." A `PropertyAccess` is that property **lowered to its concrete pieces**: `expr`
    is the blob column (e.g. `events.properties`), `keys` is the path into it, and the node's own type is the value type of
    the read — a nullable String. It has dropped the "I'm an unresolved property" meaning (it carries *no* `PropertyType`),
    so nothing downstream mistakes it for one and re-runs property logic on it.

    It does **not** decide where the value ultimately comes from. Lowering produces a `PropertyAccess` for *every* blob
    property — a materialized one and a raw one look identical at this stage. On ClickHouse, the next pass (the
    materialized-column / property-group / skip-index physical passes) may rewrite this node to a concrete column read — a
    faster source of the *same* value — when a backing column exists. Raw JSON is only the **default rendering if nothing
    rewrites it**: each printer renders a surviving node mechanically in its own JSON syntax via `visit_property_access`
    (ClickHouse `JSONExtractRaw` + null/quote scrub; Postgres/DuckDB `->`/`->>`) and makes no physical-column decision —
    that is the whole point of this split. For the warehouse dialects there is no second pass, so the node always renders
    as the extract. `keys` mirrors a `PropertyType.chain` —
    string object keys and integer array indices, passed through untyped so each dialect's `_json_property_args` handles
    them just like the legacy `visit_property_type` blob fallback did.
    """

    expr: Expr
    keys: list[str | int]
    # Carried over from `PropertyType.as_json`: a JSON function rewrite asked for the key's JSON text.
    as_json: bool = False


@dataclass(frozen=False, kw_only=True, slots=True)
class JsonSubcolumnAccess(Expr):
    """ClickHouse JSON subcolumn read emitted after property lowering.

    This is ClickHouse-specific and is only created by the physical property-resolution pass. The logical
    `PropertyAccess` node stays dialect-neutral; this node exists so the ClickHouse printer can emit
    `events.properties.`foo`` rather than pretending `properties.foo` is one escaped column name.

    `map_subcolumn` names a subcolumn of a Map path, such as `keys` or `key_<map key>`. It is one identifier segment
    with the map key as stored, so a dot in the key does not separate path segments there.
    """

    expr: Expr
    keys: list[str]
    map_subcolumn: str | None = None


@dataclass(kw_only=True, slots=True)
class Lambda(Expr):
    args: list[str]
    expr: Expr | Block


@dataclass(kw_only=True, slots=True, frozen=False)
class Constant(Expr):
    value: Any
    # When True, the SQL printer routes this constant through
    # ``HogQLContext.add_sensitive_value`` so the placeholder key gets the
    # ``_sensitive`` suffix and ``substitute_params_for_display`` redacts the
    # value to ``[HIDDEN]``
    is_sensitive: bool | None = None
    # Internal ClickHouse-printer hint. Set True only on fixed scrubbing sentinels (the nullIf ''/'null' literals, the
    # quote-trim regex, the 'true'/'false' the property group stores booleans as), to render them inline instead of as a
    # bound parameter — matching the inline string the `json_extract_trim_quotes` helper emits. The printer enforces a
    # fixed allowlist (`INLINE_SENTINEL_LITERALS`), so it can never inline arbitrary text. Unset (None) by default, like `type`, so the "skip None" AST serializers (Hog
    # compilers, `pretty_dataclasses` snapshots) leave it out.
    inline_sentinel: bool | None = None


# Allowlist for `Keyword.name`; the SQL printer interpolates it verbatim (CH returns `name` directly, Postgres uppercases). Restricted to the Postgres-family time pseudo-functions from `resolver.POSTGRES_KEYWORD_TYPES` — a broader `str.isidentifier()` check would still admit arbitrary Python identifiers and let them emit as unquoted ClickHouse tokens.
VALID_KEYWORD_NAMES = frozenset(
    {
        "current_date",
        "current_time",
        "current_timestamp",
        "localtime",
        "localtimestamp",
    }
)


@dataclass(kw_only=True, slots=True)
class Keyword(Expr):
    name: str

    def __post_init__(self):
        if self.name not in VALID_KEYWORD_NAMES:
            raise ValueError(f"Invalid Keyword name: {self.name!r}")


@dataclass(kw_only=True, slots=True)
class Field(Expr):
    chain: list[str | int]
    from_asterisk: bool = False


@dataclass(kw_only=True, slots=True)
class ColumnsExpr(Expr):
    regex: Optional[str] = None
    columns: Optional[list[Expr]] = None
    all_columns: bool = False
    exclude: Optional[list[str]] = None
    replace: Optional[dict[str, Expr]] = None


@dataclass(kw_only=True, slots=True)
class SpreadExpr(Expr):
    expr: Expr


@dataclass(kw_only=True, slots=True)
class Placeholder(Expr):
    expr: Expr

    @property
    def chain(self) -> list[str | int] | None:
        expr = self.expr
        while isinstance(expr, Alias):
            expr = expr.expr
        return expr.chain if isinstance(expr, Field) else None

    @property
    def field(self) -> str | None:
        return ".".join(str(chain) for chain in self.chain) if self.chain else None


@dataclass(kw_only=True, slots=True)
class NamedArgument(Expr):
    name: str
    value: Expr


@dataclass(kw_only=True, slots=True)
class PositionalRef(Expr):
    index: int


@dataclass(kw_only=True, slots=True)
class Call(Expr):
    name: str
    """Function name"""
    args: list[Expr]
    params: Optional[list[Expr]] = None
    """
    Parameters apply to some aggregate functions, see ClickHouse docs:
    https://clickhouse.com/docs/en/sql-reference/aggregate-functions/parametric-functions
    """
    distinct: bool = False
    within_group: Optional[list["OrderExpr"]] = None
    order_by: Optional[list["OrderExpr"]] = None
    filter_expr: Optional[Expr] = None


@dataclass(kw_only=True, slots=True)
class ExprCall(Expr):
    expr: Expr
    args: list[Expr]


@dataclass(kw_only=True, slots=True)
class JoinConstraint(Expr):
    expr: Expr
    constraint_type: Literal["ON", "USING"]

    def __post_init__(self):
        if self.constraint_type not in VALID_JOIN_CONSTRAINT_TYPES:
            raise ValueError(f"Invalid join constraint type: {self.constraint_type}")


@dataclass(kw_only=True, slots=True)
class UnpivotColumn(Expr):
    value_columns: Expr
    name_columns: Expr
    unpivot_values: list[Expr]


@dataclass(kw_only=True, slots=True)
class UnpivotExpr(Expr):
    table: Expr
    columns: list[UnpivotColumn]
    include_nulls: bool = False


@dataclass(kw_only=True, slots=True)
class PivotColumn(Expr):
    column: Expr
    values: list[Expr]


@dataclass(kw_only=True, slots=True)
class PivotExpr(Expr):
    table: Expr
    aggregates: list[Expr]
    columns: list[PivotColumn]
    group_by: Optional[list[Expr]] = None


@dataclass(kw_only=True, slots=True, frozen=False)
class JoinExpr(Expr):
    # :TRICKY: When adding new fields, make sure they're handled in visitor.py and resolver.py
    type: Optional[TableOrSelectType] = None

    join_type: Optional[str] = None
    table: Optional[
        Union[
            "SelectQuery",
            "SelectSetQuery",
            "ValuesQuery",
            "UnpivotExpr",
            "PivotExpr",
            "Placeholder",
            "HogQLXTag",
            "Field",
        ]
    ] = None
    table_schema: Optional[Table] = None
    cte_name: Optional[str] = None
    table_args: Optional[list[Expr]] = None
    alias: Optional[str] = None
    column_aliases: Optional[list[str]] = None
    table_final: Optional[bool] = None
    constraint: Optional[JoinConstraint] = None
    next_join: Optional["JoinExpr"] = None
    sample: Optional["SampleExpr"] = None

    def __post_init__(self):
        if self.join_type is None:
            return

        if self.join_type.startswith("GLOBAL ") and self.join_type.removeprefix("GLOBAL ") in VALID_JOIN_TYPES:
            return

        if self.join_type not in VALID_JOIN_TYPES:
            raise ValueError(f"Invalid join type: {self.join_type}")


@dataclass(kw_only=True, slots=True)
class WindowFrameExpr(Expr):
    frame_type: Optional[Literal["CURRENT ROW", "PRECEDING", "FOLLOWING"]] = None
    frame_value: Optional[Union[int, Expr]] = None


@dataclass(kw_only=True, slots=True)
class WindowExpr(Expr):
    partition_by: Optional[list[Expr]] = None
    order_by: Optional[list[OrderExpr]] = None
    frame_method: Optional[Literal["ROWS", "RANGE"]] = None
    frame_start: Optional[WindowFrameExpr] = None
    frame_end: Optional[WindowFrameExpr] = None


@dataclass(kw_only=True, slots=True)
class WindowFunction(Expr):
    name: str
    args: Optional[list[Expr]] = None
    exprs: Optional[list[Expr]] = None
    over_expr: Optional[WindowExpr] = None
    over_identifier: Optional[str] = None


@dataclass(kw_only=True, slots=True)
class LimitByExpr(Expr):
    n: Expr
    exprs: list[Expr]
    offset_value: Optional[Expr] = None


@dataclass(kw_only=True, slots=True)
class GroupingSet(Expr):
    exprs: list[Expr]


@dataclass(kw_only=True, slots=True)
class SelectQuery(Expr):
    # :TRICKY: When adding new fields, make sure they're handled in visitor.py and resolver.py
    type: Optional[SelectQueryType] = None
    ctes: Optional[dict[str, CTE]] = None
    select: list[Expr]
    distinct: Optional[bool] = None
    select_from: Optional[JoinExpr] = None
    array_join_op: Optional[str] = None
    array_join_list: Optional[list[Expr]] = None
    window_exprs: Optional[dict[str, WindowExpr]] = None
    where: Optional[Expr] = None
    prewhere: Optional[Expr] = None
    having: Optional[Expr] = None
    qualify: Optional[Expr] = None
    group_by: Optional[list[Expr]] = None
    group_by_mode: Optional[str] = None  # None, "all", "grouping_sets", "cube", "rollup"
    order_by: Optional[list[OrderExpr]] = None
    interpolate: Optional[list[InterpolateExpr]] = None
    limit: Optional[Expr] = None
    limit_by: Optional[LimitByExpr] = None
    limit_with_ties: Optional[bool] = None
    limit_percent: Optional[bool] = None
    offset: Optional[Expr] = None
    settings: Optional[HogQLQuerySettings] = None
    view_name: Optional[str] = None

    @classmethod
    def empty(
        cls,
        *,
        columns: dict[str, FieldOrTable] | None = None,
    ) -> "SelectQuery":
        """Returns an empty SelectQuery that evaluates to no rows.

        Creates a query that selects NULL with a WHERE clause that is always false,
        effectively returning zero rows while maintaining valid SQL syntax.
        """

        if columns is None:
            columns = {"_": UnknownDatabaseField(name="_")}

        return SelectQuery(
            select=[
                Alias(alias=column, expr=Constant(value=cast(DatabaseField, field).default_value()))
                for (column, field) in columns.items()
            ],
            where=Constant(value=False),
        )


@dataclass(kw_only=True, slots=True)
class ValuesQuery(Expr):
    type: Optional[SelectQueryType] = None
    rows: list[list[Expr]]


SetOperator = Literal[
    "UNION ALL",
    "UNION DISTINCT",
    "UNION ALL BY NAME",
    "UNION DISTINCT BY NAME",
    "INTERSECT",
    "INTERSECT ALL",
    "INTERSECT DISTINCT",
    "INTERSECT BY NAME",
    "INTERSECT ALL BY NAME",
    "INTERSECT DISTINCT BY NAME",
    "EXCEPT",
    "EXCEPT ALL",
    "EXCEPT BY NAME",
    "EXCEPT ALL BY NAME",
]


@dataclass(kw_only=True, slots=True)
class SelectSetNode(AST):
    select_query: Union["SelectQuery", "SelectSetQuery"]
    set_operator: SetOperator

    def __post_init__(self):
        if self.set_operator not in get_args(SetOperator):
            raise ValueError("Invalid Set Operator")

    # This is part of the visitor pattern from visitor.py, so we can visit and copy the SelectSetNode
    def accept(self, visitor):
        return visitor.visit_select_set_node(self)


@dataclass(kw_only=True, slots=True)
class SelectSetQuery(Expr):
    type: Optional[SelectSetQueryType] = None
    initial_select_query: Union["SelectQuery", "SelectSetQuery"]
    subsequent_select_queries: list[SelectSetNode]
    limit: Optional[Expr] = None
    offset: Optional[Expr] = None
    limit_percent: Optional[bool] = None
    limit_with_ties: Optional[bool] = None

    def select_queries(self):
        return [self.initial_select_query] + [node.select_query for node in self.subsequent_select_queries]

    @classmethod
    def create_from_queries(
        cls, queries: Sequence[Union["SelectQuery", "SelectSetQuery"]], set_operator: SetOperator
    ) -> Union["SelectQuery", "SelectSetQuery"]:
        if len(queries) == 0:
            raise ValueError("Cannot create a SelectSetQuery from an empty list of queries")
        elif len(queries) == 1:
            return queries[0]

        return SelectSetQuery(
            initial_select_query=queries[0],
            subsequent_select_queries=[
                SelectSetNode(select_query=query, set_operator=set_operator) for query in queries[1:]
            ],
        )


SAMPLE_RATIO_ERROR = "SAMPLE takes a number or a fraction of two numbers, such as SAMPLE 0.1 or SAMPLE 1/10"


def _is_number_constant(node: object) -> bool:
    return isinstance(node, Constant) and isinstance(node.value, int | float) and not isinstance(node.value, bool)


@dataclass(kw_only=True, slots=True, frozen=False)
class RatioExpr(Expr):
    left: Constant
    right: Optional[Constant] = None

    def __post_init__(self) -> None:
        if not self.holds_only_numbers():
            raise ValueError(SAMPLE_RATIO_ERROR)

    def holds_only_numbers(self) -> bool:
        # The SQL printer writes the two operands into the query text with only a `/` between them, so an operand
        # that is not a number would become part of the SQL around it.
        return _is_number_constant(self.left) and (self.right is None or _is_number_constant(self.right))


@dataclass(kw_only=True, slots=True, frozen=False)
class SampleExpr(Expr):
    # k or n
    sample_value: RatioExpr
    offset_value: Optional[RatioExpr] = None

    def samples_all_rows(self) -> bool:
        """`SAMPLE 1` with no denominator and no offset reads every row. The printers drop it."""
        return self.sample_value.left.value == 1 and self.sample_value.right is None and self.offset_value is None


@dataclass(kw_only=True, slots=True)
class HogQLXAttribute(AST):
    name: str
    value: Any


@dataclass(kw_only=True, slots=True)
class HogQLXTag(Expr):
    kind: str
    attributes: list[HogQLXAttribute]

    def to_dict(self):
        return {
            "kind": self.kind,
            **{a.name: a.value for a in self.attributes},
        }


def create_ast_classes_mapping() -> dict[str, type[AST]]:
    current_module = sys.modules[__name__]
    ast_classes: dict[str, type[AST]] = {}

    for name, obj in inspect.getmembers(current_module, inspect.isclass):
        if issubclass(obj, AST) and obj is not AST:
            ast_classes[name] = obj

    return ast_classes


# Call the function to dynamically generate AST_CLASSES
AST_CLASSES = create_ast_classes_mapping()
