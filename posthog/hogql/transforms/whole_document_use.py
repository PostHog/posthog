"""Rejects calculations on a whole JSON document of the native events table."""

from collections.abc import Iterable
from typing import TYPE_CHECKING

from posthog.hogql import ast
from posthog.hogql.base import AST
from posthog.hogql.errors import QueryError
from posthog.hogql.functions.clickhouse.json import JSON_KEY_PATH_FUNCTIONS, JSON_TYPED_PATH_FUNCTIONS
from posthog.hogql.resolver_utils import behind_hidden_alias
from posthog.hogql.transforms.grouped_clauses import reads_events_json_document, source_select_type
from posthog.hogql.visitor import TraversingVisitor

from posthog.clickhouse.query_tagging import AccessMethod, Product, get_query_tags

if TYPE_CHECKING:
    from posthog.hogql.context import HogQLContext

WHOLE_DOCUMENT_USE_ERROR = (
    "Can't filter, sort or calculate on the whole properties column. "
    "Select it as a column, or use the properties you need, like properties.$current_url."
)

# The nodes that hand the value of a child on unchanged, so a document below one is still only being returned.
_PASSES_VALUE_ON = (ast.Alias, ast.Tuple, ast.Field, ast.SelectQuery, ast.SelectSetQuery, ast.CTE, ast.JoinExpr)


def may_calculate_on_whole_document(team_id: int | None) -> bool:
    """Says whether the query being compiled may calculate on a whole JSON document of the events table.

    A request that recorded an access method other than a shared link may not: a personal API key, a project secret
    key, an OAuth token or another access token. PostHog AI may not either. Their sender gets the error back and can
    rewrite the query. Every other query may. A job that runs unattended, such as a batch export, an alert check or a
    view build, records no access method, and it would stop working with nobody there to read the error. An access
    method added later is rejected until this function allows it.

    A project that staff list in the feature flag new-events-table-whole-properties-calculations is exempt.
    """
    tags = get_query_tags()
    # The task that runs a request's query on a worker inherits the request's tags, so the query of an API-key
    # request is rejected there as well.
    if tags.access_method in (None, AccessMethod.SHARING_TOKEN) and tags.product != Product.MAX_AI:
        return True
    from posthog.models.event.new_events_schema import (  # noqa: PLC0415 -- keeps the printer importable without Django
        project_may_calculate_on_whole_properties,
    )

    return project_may_calculate_on_whole_properties(team_id)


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


def _reads_one_key_of_a_field(call: ast.Call) -> bool:
    """Whether a JSON function reads, from a field, the key that a constant argument names."""
    if call.name not in JSON_KEY_PATH_FUNCTIONS or not call.args:
        return False
    path_args = call.args[1:-1] if call.name in JSON_TYPED_PATH_FUNCTIONS else call.args[1:]
    if not (path_args and isinstance(path_args[0], ast.Constant) and isinstance(path_args[0].value, str)):
        return False
    # An alias written on the document holds the whole document for the rest of the query, so the call is not
    # rewritten to a read of the key and reads the whole document as well.
    document = behind_hidden_alias(call.args[0])
    # On the legacy table `toString(properties)` is the stored document, so queries pass it to JSON functions.
    if isinstance(document, ast.Call) and document.name == "toString" and len(document.args) == 1:
        document = behind_hidden_alias(document.args[0])
    return isinstance(document, ast.Field)


class _WholeDocumentUse(TraversingVisitor):
    def __init__(self, context: "HogQLContext", sources: _Sources) -> None:
        super().__init__()
        self.context = context
        self.sources = sources
        # Whether the node being visited only hands its value on: to the select list, or from there to the query around.
        self._handed_on = True
        self._carries_memo: dict[int, bool] = {}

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
        columns = self._source_columns(field_type)
        if columns is None:
            return reads_events_json_document(field_type, self.context)
        return any(self._carries_document(column) for column in columns)

    def _source_columns(self, field_type: ast.FieldType) -> list[ast.Expr] | None:
        """The select columns that a field of a subquery, a CTE or a set operation reads, one for each branch. None
        when the field reads a table, or a select whose node is not in the query being checked."""
        select_type = source_select_type(field_type.table_type)
        if not isinstance(select_type, (ast.SelectQueryType, ast.SelectSetQueryType)):
            return None
        selects = [self.sources.selects.get(id(leaf)) for leaf in _leaf_types(select_type)]
        first = selects[0]
        if first is None:
            return None
        # The branches of a set operation line their columns up by position, under the names of the first branch.
        for position, column in enumerate(first.select):
            if _output_name(column) == field_type.name:
                return [
                    select.select[position]
                    for select in selects
                    if select is not None and position < len(select.select)
                ]
        return None

    def _reject_document(self, expr: ast.Expr) -> None:
        if self._carries_document(expr):
            raise QueryError(WHOLE_DOCUMENT_USE_ERROR, node=expr)

    def _reject_documents(self, exprs: list[ast.Expr]) -> None:
        for expr in exprs:
            self._reject_document(expr)

    def visit(self, node: AST | None) -> None:
        outer = self._handed_on
        # A value stays handed on only below a node that passes it on unchanged. Any other node calculates on it.
        self._handed_on = outer and (
            isinstance(node, _PASSES_VALUE_ON) or (isinstance(node, ast.Call) and node.name == "tuple")
        )
        super().visit(node)
        self._handed_on = outer

    def _visit_all(self, nodes: Iterable[AST | None], *, handed_on: bool) -> None:
        outer = self._handed_on
        self._handed_on = handed_on
        for node in nodes:
            self.visit(node)
        self._handed_on = outer

    def visit_field(self, node: ast.Field) -> None:
        if not self._handed_on:
            self._reject_document(node)

    def visit_call(self, node: ast.Call) -> None:
        # A key read by name reads one subcolumn of its document, so the document is not visited.
        args = node.args[1:] if _reads_one_key_of_a_field(node) else node.args
        for expr in (*args, *(node.params or []), *(node.within_group or []), *(node.order_by or [])):
            self.visit(expr)
        self.visit(node.filter_expr)

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        # A subquery in FROM hands its columns to the fields that read them, and each of those is checked.
        self._visit_all([node.table], handed_on=True)
        self._visit_all([*(node.table_args or []), node.constraint, node.next_join], handed_on=False)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        if not self._handed_on:
            # A subquery inside an expression, as in `uuid IN (SELECT ...)`: the expression reads every column of it.
            self._reject_documents(node.select)
        self._visit_all([node.select_from, *(node.ctes or {}).values()], handed_on=True)
        # DISTINCT compares the documents of every row the query reads.
        self._visit_all(node.select, handed_on=not node.distinct)
        self._visit_all(
            [
                *(node.array_join_list or []),
                node.where,
                node.prewhere,
                node.having,
                node.qualify,
                node.limit,
                node.offset,
                *(node.group_by or []),
                *(node.order_by or []),
                *(node.interpolate or []),
                node.limit_by,
                *(node.window_exprs or {}).values(),
            ],
            handed_on=False,
        )
        # ClickHouse reads a bare integer in ORDER BY or LIMIT BY as the number of a select column.
        sort_keys = [order.expr for order in node.order_by or []]
        for key in (*sort_keys, *(node.limit_by.exprs if node.limit_by else [])):
            if isinstance(key, ast.Constant) and type(key.value) is int and 1 <= key.value <= len(node.select):
                self._reject_document(node.select[key.value - 1])

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        if any(not branch.set_operator.startswith("UNION ALL") for branch in node.subsequent_select_queries):
            # Every set operation but UNION ALL compares whole rows of its branches.
            for select in _leaf_selects(node):
                self._reject_documents(select.select)
        super().visit_select_set_query(node)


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
