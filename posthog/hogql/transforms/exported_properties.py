"""Exported properties narrowing.

A select that exports the events `properties` blob to readers that only read keys of it exports a map of those keys
instead, under the same name:

    SELECT properties.email FROM (SELECT properties FROM events)
    ->
    SELECT replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(properties['email']), ''), 'null'), '^"|"$', '')
    FROM (SELECT map('email', JSONExtractRaw(events.properties, 'email')) AS properties FROM events)

On the native JSON events table the exported blob is a document rebuilt per row from every stored property, and the
reader parses that text again; the map reads one subcolumn per key instead. The column keeps its name, so a select that
passes it through to its own reader needs no change, and a reader looks a key up in the map where it extracted it from
the blob before.

The map holds each key's JSON text as `JSONExtractRaw(blob, key)` returned it. On the native table the property
resolution pass supplies that text from the key's own stored column (`stored_key_json_text`), or declines when no single
column holds what the rebuilt document shows, and a declined key keeps the blob. Neither is a property read: a property
read gets the property-definition type and, on the legacy table, a materialized column, which reads an empty string as
NULL and decodes escapes. The reader's own extract stays around the lookup, so a missing key still reads as `''` and
then NULL.

A blob stays a blob when any reader reads it whole (`SELECT properties`, `JSONHas(properties, k)`, a DISTINCT, GROUP BY
or ORDER BY on the column, a bare alias reference), when the resolution pass declines a key a native reader asks for,
or when any column that carries the same value cannot be narrowed: the columns a blob passes through and the branches
of a UNION ALL form one group, decided together. No blob of a query is narrowed when that would change the text of an
unaliased function column that a field reads by name (`_renames_a_function_column`). The decision runs on the reads
`ProjectionPushdownOptimizer` collected, after it pruned.
"""

from collections import defaultdict
from typing import TYPE_CHECKING

from posthog.hogql import ast
from posthog.hogql.compilation import compilation_budget
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.models import StringJSONDatabaseField
from posthog.hogql.database.schema.events import EventsTable
from posthog.hogql.database.schema.util.null_sentinels import null_if_sentinels
from posthog.hogql.visitor import TraversingVisitor, clone_expr

if TYPE_CHECKING:
    from posthog.hogql.transforms.projection_pushdown import ProjectionPushdownOptimizer, SubqueryNode

_MAP_TYPE_NAME = "Map(String, Nullable(String))"


def narrow_exported_properties(
    optimizer: "ProjectionPushdownOptimizer", context: HogQLContext, root: "SubqueryNode"
) -> None:
    """Mutates the optimized query in place."""
    _ExportedPropertiesNarrower(optimizer, context, root).run()


def document_key_extract(document: ast.Expr, chain: list[str | int]) -> ast.Expr:
    """The key's raw JSON text with the quotes trimmed, as the printer renders a property read of a text document."""
    extract = ast.Call(
        name="JSONExtractRaw",
        args=[document, *(ast.Constant(value=key) for key in chain)],
        type=ast.StringType(nullable=False),
    )
    return ast.Call(
        name="replaceRegexpAll",
        args=[null_if_sentinels(extract), ast.Constant(value='^"|"$'), ast.Constant(value="")],
        type=ast.StringType(nullable=True),
    )


def _map_type() -> ast.MapType:
    return ast.MapType(key_type=ast.StringType(nullable=False), value_type=ast.StringType(nullable=True))


def _key_json_text(source: ast.Field, key: str, context: HogQLContext) -> ast.Expr | None:
    """The key's JSON text as `JSONExtractRaw(blob, key)` returns it, read from the events table (module docstring), or
    None when the native table has no single stored column for it."""
    if context.uses_new_events_schema():
        # Deferred: the resolution pass imports the printer, which imports the pruner and so this module.
        from posthog.hogql.transforms.clickhouse_property_resolution import stored_key_json_text  # noqa: PLC0415

        field_type = source.type
        assert isinstance(field_type, ast.FieldType)
        return stored_key_json_text(field_type, key, context)
    return ast.Call(
        name="JSONExtractRaw",
        args=[clone_expr(source, clear_types=False), ast.Constant(value=key)],
        type=ast.StringType(nullable=False),
    )


def _column_name(expr: ast.Expr) -> str | None:
    if isinstance(expr, ast.Alias):
        return expr.alias
    if isinstance(expr, ast.Field) and expr.chain:
        return str(expr.chain[-1])
    return None


def _unwrap_aliases(expr: ast.Expr) -> ast.Expr:
    while isinstance(expr, ast.Alias):
        expr = expr.expr
    return expr


class _FunctionColumnReads(TraversingVisitor):
    """Walks a query for the subquery column names its fields read, and for the key reads and selects inside each
    unaliased function column of a select."""

    def __init__(self, optimizer: "ProjectionPushdownOptimizer", rewritable: set[int]) -> None:
        super().__init__()
        self.optimizer = optimizer
        self.rewritable = rewritable
        self.names_read: dict[int, set[str]] = defaultdict(set)
        self.inside: dict[int, set[int]] = {}
        self._open: list[set[int]] = []

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        self._hold(node)
        for column in node.select:
            if isinstance(column, ast.Call):
                self.inside[id(column)] = set()
        super().visit_select_query(node)

    def visit_call(self, node: ast.Call) -> None:
        inside = self.inside.get(id(node))
        if inside is None:
            super().visit_call(node)
            return
        self._open.append(inside)
        super().visit_call(node)
        self._open.pop()

    def visit_field(self, node: ast.Field) -> None:
        # The default walk of every field's type is skipped: a type holds no select column, and the walk is slow on
        # a large query.
        self._hold(node)
        field_type = node.type.field_type if isinstance(node.type, ast.PropertyType) else node.type
        if isinstance(field_type, ast.FieldType | ast.ExpressionFieldType):
            subquery = self.optimizer.child_for(field_type.table_type)
            if subquery is not None:
                self.names_read[id(subquery)].add(field_type.name)

    def _hold(self, node: ast.AST) -> None:
        if id(node) in self.rewritable:
            for inside in self._open:
                inside.add(id(node))


class _ExportedPropertiesNarrower:
    def __init__(self, optimizer: "ProjectionPushdownOptimizer", context: HogQLContext, root: "SubqueryNode") -> None:
        self.optimizer = optimizer
        self.context = context
        self.root = root
        self._registered = {id(node) for node in optimizer.subquery_map.values()}
        self._exprs_by_name: dict[int, dict[str, ast.Expr]] = {}

    def run(self) -> None:
        groups = self._column_groups()
        if groups and self._renames_a_function_column(groups):
            return
        for group in groups:
            if not all(self._allows_map(node, name) for node, name in group):
                continue
            for node, name in group:
                self._rewrite_reads(node, name)
                if isinstance(node, ast.SelectQuery) and self._events_source(node, name) is not None:
                    self._rewrite_export(node, name)

    def _renames_a_function_column(self, groups: list[list[tuple["SubqueryNode", str]]]) -> bool:
        """Whether narrowing would change the text of an unaliased function column that a field reads by name.

        The resolver names an unaliased function column after its HogQL text, and a field of an enclosing query refers
        to the column by that name. The ClickHouse printer derives the name again from the column's text when it
        prints. A key read re-pointed inside the column, or an export narrowed inside it, changes that text, so the
        field would ask for a name the select no longer exports. An alias added here cannot keep the name, because
        passes that run later change the text of other reads in the column, and the name the printer ends up with is
        not known yet.

        The answer covers the whole query, and `run` then narrows nothing. Narrowing the other groups would leave a
        narrowed subquery beside a copy of it that kept the blob, and ClickHouse names the unaliased columns of the two
        differently."""
        protected = self._inside_function_columns_read_by_name()
        if not protected:
            return False
        for group in groups:
            if not all(self._allows_map(node, name) for node, name in group):
                continue
            for node, name in group:
                reads = self.optimizer.reads.get((id(node), name))
                if reads is not None and not protected.isdisjoint(reads.sites):
                    return True
                if (
                    isinstance(node, ast.SelectQuery)
                    and id(node) in protected
                    and self._events_source(node, name) is not None
                ):
                    return True
        return False

    def _inside_function_columns_read_by_name(self) -> set[int]:
        """The key reads and selects inside the unaliased function columns of each select that has a function column a
        field reads by name. The select's other function columns count as well: two function columns can share a
        generated name, and the resolver and the printer then disagree on which of them the name refers to."""
        read_sites = {site for reads in self.optimizer.reads.values() for site in reads.sites}
        walk = _FunctionColumnReads(self.optimizer, read_sites | self._registered | set(self.optimizer.union_of))
        walk.visit(self.root)
        inside: set[int] = set()
        for subquery in self.optimizer.subquery_map.values():
            # A set query takes its column names from its first branch
            select = subquery
            while isinstance(select, ast.SelectSetQuery):
                select = select.initial_select_query
            columns = select.type.columns if select.type is not None else {}
            if any(isinstance(columns.get(name), ast.CallType) for name in walk.names_read.get(id(subquery), ())):
                for column in select.select:
                    inside |= walk.inside.get(id(column), set())
        return inside

    def _column_groups(self) -> list[list[tuple["SubqueryNode", str]]]:
        """The columns that carry one value between them, so one decision covers them all: a column and the child
        column it passes through, a set query's column and the same column of each branch."""
        nodes = list({id(node): node for node in self.optimizer.subquery_map.values()}.values())
        seen: set[tuple[int, str]] = set()
        groups: list[list[tuple[SubqueryNode, str]]] = []
        budget = compilation_budget.get()
        for node in nodes:
            if budget is not None:
                budget.check_time()
            for name in self._column_names(node):
                if (id(node), name) in seen:
                    continue
                seen.add((id(node), name))
                group: list[tuple[SubqueryNode, str]] = []
                queue: list[tuple[SubqueryNode, str]] = [(node, name)]
                while queue:
                    member = queue.pop()
                    group.append(member)
                    for neighbor in self._neighbors(*member):
                        key = (id(neighbor[0]), neighbor[1])
                        if key not in seen:
                            seen.add(key)
                            queue.append(neighbor)
                groups.append(group)
        return groups

    def _neighbors(self, node: "SubqueryNode", name: str) -> list[tuple["SubqueryNode", str]]:
        neighbors: list[tuple[SubqueryNode, str]] = []
        if isinstance(node, ast.SelectSetQuery):
            for query in self.optimizer.union_queries(node):
                branch_name = self.optimizer.branch_column_name(node, query, name)
                if branch_name is not None:
                    neighbors.append((query, branch_name))
        else:
            passthrough = self._passthrough(node, name)
            if passthrough is not None:
                neighbors.append(passthrough)
        neighbors.extend(self.optimizer.passthrough_parents.get((id(node), name), {}).values())
        set_query = self.optimizer.union_of.get(id(node))
        if set_query is not None:
            set_name = self.optimizer.set_column_name(set_query, node, name)
            if set_name is not None:
                neighbors.append((set_query, set_name))
        return neighbors

    def _column_names(self, node: "SubqueryNode") -> list[str]:
        if isinstance(node, ast.SelectSetQuery):
            return self._column_names(self.optimizer.union_queries(node)[0])
        return [name for name in (_column_name(expr) for expr in node.select) if name is not None]

    def _select_expr(self, node: ast.SelectQuery, name: str) -> ast.Expr | None:
        exprs = self._exprs_by_name.get(id(node))
        if exprs is None:
            exprs = {}
            for expr in node.select:
                column = _column_name(expr)
                if column is not None and column not in exprs:
                    exprs[column] = expr
            self._exprs_by_name[id(node)] = exprs
        return exprs.get(name)

    def _source_field(self, node: ast.SelectQuery, name: str) -> ast.Field | None:
        expr = self._select_expr(node, name)
        source = _unwrap_aliases(expr) if expr is not None else None
        if isinstance(source, ast.Field) and isinstance(source.type, ast.FieldType):
            return source
        return None

    def _passthrough(self, node: ast.SelectQuery, name: str) -> tuple["SubqueryNode", str] | None:
        source = self._source_field(node, name)
        if source is None:
            return None
        assert isinstance(source.type, ast.FieldType)
        child = self.optimizer.child_for(source.type.table_type)
        return (child, source.type.name) if child is not None else None

    def _events_source(self, node: ast.SelectQuery, name: str) -> ast.Field | None:
        source = self._source_field(node, name)
        if source is None or not isinstance(source.type, ast.FieldType) or not self._is_events_properties(source.type):
            return None
        return source

    def _allows_map(self, node: "SubqueryNode", name: str) -> bool:
        """Whether this member of a column group can carry the map instead of the blob.

        A select may only pass a `properties` column along, or export it from the events table, when nothing in it
        consumes the column's value: no reader of the column itself (a bare field read, or a clause naming it by alias
        or by position), no DISTINCT, GROUP BY or HAVING, which compare or group by every column or the named ones, no
        set operation but UNION ALL, and the select is neither the query's output nor a recursive CTE. These are the
        ways a ClickHouse select can use a column's value without a field reference, so the check lives here in one
        place rather than in the pruner's read tracking.
        """
        reads = self.optimizer.reads.get((id(node), name))
        if reads is not None and reads.whole:
            return False
        set_query = self.optimizer.union_of.get(id(node))
        if set_query is not None and not self._lines_up_with_set(set_query, node, name):
            return False
        if isinstance(node, ast.SelectSetQuery):
            return all(set_node.set_operator.startswith("UNION ALL") for set_node in node.subsequent_select_queries)
        if id(node) in self.optimizer.roots or id(node) in self.optimizer.recursive_cte_exprs:
            return False
        if id(node) not in self._registered and id(node) not in self.optimizer.union_of:
            # A select inside an expression: its columns are its output
            return False
        if node.distinct or node.group_by or node.group_by_mode is not None or node.having is not None:
            return False
        if id(node) in self.optimizer.strict_set_branches:
            return False
        expr = self._select_expr(node, name)
        if expr is None:
            return False
        if any(expr is column for column in self.optimizer.positional_columns(node)):
            return False
        if expr.type is not None and id(expr.type) in self.optimizer.alias_referenced_types:
            return False
        if self._passthrough(node, name) is not None:
            return True
        source = self._events_source(node, name)
        if source is None:
            return False
        keys = reads.keys if reads is not None else set()
        return all(_key_json_text(source, key, self.context) is not None for key in keys)

    def _lines_up_with_set(self, set_query: ast.SelectSetQuery, node: "SubqueryNode", name: str) -> bool:
        """Whether the branch column sits at the position of the set query's column it feeds. A set operation pairs
        columns by position, so a map exported from a column matched by name at another position would meet the blob
        or another column there."""
        set_name = self.optimizer.set_column_name(set_query, node, name)
        if set_name is None:
            return False
        return self.optimizer.select_position(node, name) == self.optimizer.select_position(set_query, set_name)

    def _is_events_properties(self, field_type: ast.FieldType) -> bool:
        table_type = field_type.table_type
        if isinstance(table_type, ast.TableAliasType):
            table_type = table_type.table_type
        if not isinstance(table_type, ast.TableType) or not isinstance(table_type.table, EventsTable):
            return False
        database_field = field_type.resolve_database_field(self.context)
        return isinstance(database_field, StringJSONDatabaseField) and database_field.name == "properties"

    def _rewrite_reads(self, node: "SubqueryNode", name: str) -> None:
        reads = self.optimizer.reads.get((id(node), name))
        if reads is not None:
            for holder, field_node in reads.sites.values():
                self._rewrite_read(holder, field_node)

    def _rewrite_read(self, holder: ast.Alias | ast.SelectQuery, field_node: ast.Field) -> None:
        property_type = field_node.type
        assert isinstance(property_type, ast.PropertyType)
        base_chain = field_node.chain[: len(field_node.chain) - len(property_type.chain)]
        base = ast.Field(chain=list(base_chain) or [property_type.field_type.name], type=property_type.field_type)
        lookup = ast.ArrayAccess(
            array=base, property=ast.Constant(value=property_type.chain[0]), type=ast.StringType(nullable=True)
        )
        new_expr = document_key_extract(lookup, list(property_type.chain[1:]))
        if isinstance(holder, ast.SelectQuery):
            position = next(index for index, column in enumerate(holder.select) if column is field_node)
            # The cached names and positions keep the replaced field, as the column groups were decided with it.
            holder.select[position] = new_expr
            return
        holder.expr = new_expr
        if isinstance(holder.type, ast.FieldAliasType):
            # The resolver shares this type object with the select scope's column and alias maps
            holder.type.type = new_expr.type or ast.UnknownType()

    def _rewrite_export(self, node: ast.SelectQuery, name: str) -> None:
        expr = self._select_expr(node, name)
        source = self._events_source(node, name)
        assert expr is not None and source is not None
        reads = self.optimizer.reads.get((id(node), name))
        map_expr = self._map_expr(source, sorted(reads.keys) if reads is not None else [])
        innermost: ast.Alias | None = None
        current = expr
        while isinstance(current, ast.Alias):
            innermost = current
            current = current.expr
        if innermost is None:
            replacement = ast.Alias(
                alias=name,
                expr=map_expr,
                hidden=True,
                type=ast.FieldAliasType(alias=name, type=_map_type()),
            )
            node.select[node.select.index(expr)] = replacement
            self._exprs_by_name.pop(id(node), None)
            if isinstance(node.type, ast.SelectQueryType):
                node.type.columns[name] = replacement.type or ast.UnknownType()
            return
        innermost.expr = map_expr
        if isinstance(innermost.type, ast.FieldAliasType):
            innermost.type.type = _map_type()

    def _map_expr(self, source: ast.Field, keys: list[str]) -> ast.Expr:
        args: list[ast.Expr] = []
        for key in keys:
            text = _key_json_text(source, key, self.context)
            assert text is not None
            args.append(ast.Constant(value=key))
            args.append(text)
        map_call = ast.Call(name="map", args=args, type=_map_type())
        if keys:
            return map_call
        # Nobody reads a key; `map()` alone has the type Nothing, which a pass-through cannot carry
        return ast.Call(name="accurateCast", args=[map_call, ast.Constant(value=_MAP_TYPE_NAME)], type=_map_type())
