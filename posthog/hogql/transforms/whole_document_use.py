"""Rejects calculations on a whole JSON document of the native events table."""

from typing import TYPE_CHECKING

from posthog.hogql import ast
from posthog.hogql.base import AST
from posthog.hogql.errors import QueryError
from posthog.hogql.functions.clickhouse.json import JSON_KEY_PATH_FUNCTIONS, JSON_TYPED_PATH_FUNCTIONS
from posthog.hogql.transforms.grouped_clauses import reads_events_json_document
from posthog.hogql.visitor import TraversingVisitor

from posthog.clickhouse.query_tagging import AccessMethod, Product, get_query_tags

if TYPE_CHECKING:
    from posthog.hogql.context import HogQLContext

WHOLE_DOCUMENT_USE_ERROR = (
    "Can't filter, sort or calculate on the whole properties column. "
    "Select it as a column, or use the properties you need, like properties.$current_url."
)


WHOLE_DOCUMENT_CALCULATION_TEAMS_SETTING = "HOGQL_WHOLE_PROPERTIES_CALCULATION_TEAMS"


def may_calculate_on_whole_document(team_id: int | None) -> bool:
    """Says whether the query being compiled may calculate on a whole JSON document of the events table.

    A query is rejected when it is signed in with anything but a shared link: an API key, an OAuth token or another
    token. A query sent by PostHog AI is rejected as well. The sender of such a query gets the error back and can
    rewrite the query. Every other query is allowed. A person in the app or on a shared link runs a query a few times
    and sees its result. A job that runs unattended, such as a batch export, an alert check or a view build, carries
    no sign-in, and it would stop working with nobody there to read the error. So a job that nobody listed here keeps
    working, and a sign-in method added later is rejected until this function allows it.

    A project in the instance setting HOGQL_WHOLE_PROPERTIES_CALCULATION_TEAMS is never rejected. Staff list a project
    there when its queries have to keep running.
    """
    tags = get_query_tags()
    # The task that runs a request's query on a worker inherits the request's tags, so the query of an API-key
    # request is rejected there as well.
    if tags.access_method in (None, AccessMethod.SHARING_TOKEN) and tags.product != Product.MAX_AI:
        return True
    from posthog.models.instance_setting import (  # noqa: PLC0415 -- keeps the printer importable without Django
        get_instance_setting,
    )

    listed = str(get_instance_setting(WHOLE_DOCUMENT_CALCULATION_TEAMS_SETTING) or "")
    return team_id in {int(part) for part in listed.split(",") if part.strip()}


# The nodes that hand the value of a child on unchanged, so a document below one is still only being returned.
_PASSES_VALUE_ON = (ast.Alias, ast.Tuple, ast.Field, ast.SelectQuery, ast.SelectSetQuery, ast.CTE, ast.JoinExpr)


def raise_on_whole_document_use(node: AST, context: "HogQLContext") -> None:
    """Rejects a query that calculates on a whole JSON document of the events table, `properties` or person properties.

    The native events table stores each key as a subcolumn and no document, so HogQL rebuilds the document for every
    row an expression runs on. A query may return a document, because the document is then the data it asks for:
    as a column, under an alias, in a tuple, and through a subquery, a CTE, a view or `UNION ALL`. A query may read
    a key by name, because that reads one subcolumn. Everything else is a calculation that named keys answer for far
    less, so it is rejected wherever it runs, also in a query around the one that reads the events table.
    """
    sources = _Sources()
    sources.visit(node)
    _WholeDocumentUse(context, sources).visit(node)


class _Sources(TraversingVisitor):
    """Each select by its type and each alias expression by the alias type. The resolver shares both types with every
    field that refers to them, which is how a reference is followed back to the expression it names."""

    def __init__(self) -> None:
        super().__init__()
        self.selects: dict[int, ast.SelectQuery] = {}
        self.aliased: dict[int, ast.Expr] = {}

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        if node.type is not None:
            self.selects[id(node.type)] = node
        super().visit_select_query(node)

    def visit_alias(self, node: ast.Alias) -> None:
        if isinstance(node.type, ast.FieldAliasType):
            self.aliased[id(node.type)] = node.expr
        super().visit_alias(node)

    def visit_field(self, node: ast.Field) -> None:
        """A field holds no select and no alias, and the base visitor would walk its type."""


def _output_name(column: ast.Expr) -> str | None:
    """The name a select gives a column that only hands a value on."""
    if isinstance(column, ast.Alias):
        return column.alias
    if isinstance(column.type, ast.FieldAliasType):
        return column.type.alias
    if isinstance(column.type, ast.FieldType):
        return column.type.name
    return None


def _leaf_types(select_type: ast.SelectQueryType | ast.SelectSetQueryType) -> list[ast.SelectQueryType]:
    if isinstance(select_type, ast.SelectQueryType):
        return [select_type]
    return [leaf for branch in select_type.types for leaf in _leaf_types(branch)]


def _leaf_selects(node: ast.SelectQuery | ast.SelectSetQuery) -> list[ast.SelectQuery]:
    if isinstance(node, ast.SelectQuery):
        return [node]
    return [leaf for branch in node.select_queries() for leaf in _leaf_selects(branch)]


def _reads_one_key(call: ast.Call) -> bool:
    """Whether a JSON function reads the key that a constant argument names from its first argument."""
    if call.name not in JSON_KEY_PATH_FUNCTIONS or not call.args:
        return False
    path_args = call.args[1:-1] if call.name in JSON_TYPED_PATH_FUNCTIONS else call.args[1:]
    return bool(path_args) and isinstance(path_args[0], ast.Constant) and isinstance(path_args[0].value, str)


class _WholeDocumentUse(TraversingVisitor):
    def __init__(self, context: "HogQLContext", sources: _Sources) -> None:
        super().__init__()
        self.context = context
        self.sources = sources
        # Whether the node being visited only hands its value on: to the select list, or from there to the query around.
        self._handed_on = True
        self._carries_memo: dict[int, bool] = {}

    def visit(self, node: AST | None) -> None:
        if node is None:
            return
        if isinstance(node, _PASSES_VALUE_ON) or (isinstance(node, ast.Call) and node.name == "tuple"):
            super().visit(node)
            return
        outer = self._handed_on
        self._handed_on = False
        try:
            super().visit(node)
        finally:
            self._handed_on = outer

    def visit_field(self, node: ast.Field) -> None:
        if not self._handed_on:
            self._reject_document(node)

    def visit_call(self, node: ast.Call) -> None:
        args = node.args
        if _reads_one_key(node):
            document = args[0]
            # On the legacy table `toString(properties)` is the stored document, so queries pass it to JSON functions.
            if isinstance(document, ast.Call) and document.name == "toString" and len(document.args) == 1:
                document = document.args[0]
            while isinstance(document, ast.Alias):
                document = document.expr
            if isinstance(document, ast.Field):
                args = args[1:]
        for expr in (*args, *(node.params or []), *(node.within_group or []), *(node.order_by or [])):
            self.visit(expr)
        self.visit(node.filter_expr)

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        outer = self._handed_on
        try:
            # A subquery in FROM hands its columns to the fields that read them, and each of those is checked.
            self._handed_on = True
            self.visit(node.table)
            self._handed_on = False
            for expr in node.table_args or []:
                self.visit(expr)
            self.visit(node.constraint)
            self.visit(node.next_join)
        finally:
            self._handed_on = outer

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        outer = self._handed_on
        if not outer:
            # A subquery inside an expression, as in `uuid IN (SELECT ...)`: the expression reads every column of it.
            self._reject_documents(node.select)
        try:
            self._handed_on = True
            self.visit(node.select_from)
            for cte in (node.ctes or {}).values():
                self.visit(cte)
            # DISTINCT compares the documents of every row the query reads.
            self._handed_on = not node.distinct
            for column in node.select:
                self.visit(column)
            self._handed_on = False
            for expr in node.array_join_list or []:
                self.visit(expr)
            for clause in (node.where, node.prewhere, node.having, node.qualify, node.limit, node.offset):
                self.visit(clause)
            for key in node.group_by or []:
                self.visit(key)
            for order in node.order_by or []:
                self._reject_document_column_number(node, order.expr)
                self.visit(order)
            for interpolate in node.interpolate or []:
                self.visit(interpolate)
            if node.limit_by is not None:
                for key in node.limit_by.exprs:
                    self._reject_document_column_number(node, key)
                self.visit(node.limit_by)
            for window in (node.window_exprs or {}).values():
                self.visit(window)
        finally:
            self._handed_on = outer

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        if any(not branch.set_operator.startswith("UNION ALL") for branch in node.subsequent_select_queries):
            # Every set operation but UNION ALL compares whole rows of its branches.
            for select in _leaf_selects(node):
                self._reject_documents(select.select)
        super().visit_select_set_query(node)

    def _reject_document_column_number(self, select: ast.SelectQuery, key: ast.Expr) -> None:
        """Rejects an ORDER BY or LIMIT BY key that is a bare integer, which ClickHouse reads as a select column."""
        if isinstance(key, ast.Constant) and type(key.value) is int and 1 <= key.value <= len(select.select):
            self._reject_document(select.select[key.value - 1])

    def _reject_documents(self, exprs: list[ast.Expr]) -> None:
        for expr in exprs:
            self._reject_document(expr)

    def _reject_document(self, expr: ast.Expr) -> None:
        if self._carries_document(expr):
            raise QueryError(WHOLE_DOCUMENT_USE_ERROR, node=expr)

    def _carries_document(self, expr: ast.Expr) -> bool:
        """Whether an expression is a whole document or a tuple that holds one, through any alias or subquery."""
        known = self._carries_memo.get(id(expr))
        if known is not None:
            return known
        if isinstance(expr, ast.Alias):
            carries = self._carries_document(expr.expr)
        elif isinstance(expr, ast.Tuple):
            carries = any(self._carries_document(item) for item in expr.exprs)
        elif isinstance(expr, ast.Call) and expr.name == "tuple":
            carries = any(self._carries_document(arg) for arg in expr.args)
        elif isinstance(expr, ast.Field):
            carries = self._type_carries_document(expr.type)
        else:
            carries = False
        self._carries_memo[id(expr)] = carries
        return carries

    def _type_carries_document(self, field_type: ast.Type | None) -> bool:
        if isinstance(field_type, ast.FieldAliasType):
            aliased = self.sources.aliased.get(id(field_type))
            if aliased is not None:
                return self._carries_document(aliased)
            field_type = field_type.type
        if not isinstance(field_type, ast.FieldType):
            return False
        table_type: ast.Type = field_type.table_type
        if isinstance(table_type, ast.CTETableAliasType):
            table_type = table_type.cte_table_type
        if isinstance(table_type, (ast.SelectQueryAliasType, ast.CTETableType, ast.SelectViewType)):
            table_type = table_type.select_query_type
        if not isinstance(table_type, (ast.SelectQueryType, ast.SelectSetQueryType)):
            return reads_events_json_document(field_type, self.context)
        leaves = _leaf_types(table_type)
        selects = [self.sources.selects.get(id(leaf)) for leaf in leaves]
        first = selects[0]
        if first is None:
            return reads_events_json_document(field_type, self.context)
        # The branches of a set operation line their columns up by position, under the names of the first branch.
        for position, column in enumerate(first.select):
            if _output_name(column) == field_type.name:
                return any(
                    select is not None
                    and position < len(select.select)
                    and self._carries_document(select.select[position])
                    for select in selects
                )
        return reads_events_json_document(field_type, self.context)
