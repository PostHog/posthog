"""Filter events by person before the persons-on-events override join.

When `person_distinct_id_overrides` corrects person ids, `events.person_id` expands to

    if(not(empty(override.distinct_id)), override.person_id, event_person_id)

That expression reads the override join, so ClickHouse evaluates a filter such as `person_id = X` after the join.
ClickHouse then reads every column that the query needs, such as the properties JSON, for every event of the project
that the other filters keep.

For the first top-level `person_id = X` or `person_id IN (X, ...)` term of the WHERE, this transform adds a PREWHERE
that reads only events columns:

    event_person_id IN (X, ...) OR distinct_id GLOBAL IN (SELECT DISTINCT distinct_id
                                                          FROM raw_person_distinct_id_overrides
                                                          WHERE person_id IN (X, ...))

The PREWHERE keeps every event whose person is X. Such an event either has an override that points to X, or it has no
override and its `event_person_id` is X. The subquery holds every distinct_id whose latest override row points to X,
and it can also hold rows of older versions and deleted rows that no merge has removed yet. So the PREWHERE can also
keep an event whose override now points to another person. The WHERE keeps the original term, so it drops that event.
The result does not change.

The join reads the overrides table once from each events shard, and the subquery reads it once more. Each read of this
Distributed table can go to a different replica, so while replicas lag the two reads can disagree, and the query can
miss events of a distinct_id whose override just changed. Without this transform the query has the same exposure
across events shards.

The transform skips an id list of more than `MAX_PREFILTER_PERSON_IDS` ids, because it copies each list twice into the
query text and ClickHouse rejects a query text larger than `max_query_size` before it reads any data.

ClickHouse moves no WHERE filter to PREWHERE when the query has a PREWHERE of its own. The other filters stay in WHERE
and run on the events that the PREWHERE keeps.

The transform resolves only the PREWHERE that it adds, in the scope of its SELECT, and leaves the resolved query as it
is. A second resolution of the whole query would bind the fields inside the expanded `person_id` outside the isolated
scope of the expression field, where a SELECT alias such as `... AS event_person_id` can capture them.
"""

from typing import TypeGuard

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.lazy_join_tags import PERSON_DISTINCT_ID_OVERRIDES
from posthog.hogql.database.schema.events import EventsTable
from posthog.hogql.database.schema.util.where_clause_extractor import extract_uuid_constants, top_level_conjuncts
from posthog.hogql.resolver import resolve_types
from posthog.hogql.resolver_utils import get_long_table_name
from posthog.hogql.visitor import TraversingVisitor

OVERRIDES_TABLE = "raw_person_distinct_id_overrides"

_PERSON_ID_OPS = (ast.CompareOperationOp.Eq, ast.CompareOperationOp.In)

# Two copies of 2,000 UUIDs add less than 250 KB to the query text, far below MAX_QUERY_SIZE_BYTES. This is the same
# limit as SESSION_ID_LITERAL_PUSHDOWN_MAX_IDS, which guards the same risk for the session id pushdown.
MAX_PREFILTER_PERSON_IDS = 2000


def add_person_id_prefilter(node: ast.AST, context: HogQLContext) -> None:
    """Sets the PREWHERE of each qualifying SELECT in `node`, which must have resolved types."""
    _PersonIdPrefilter(context).visit(node)


class _PersonIdPrefilter(TraversingVisitor):
    def __init__(self, context: HogQLContext) -> None:
        super().__init__()
        self.context = context

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        # The subquery reads the overrides table. Inside a saved view that read belongs to the view, not to the caller.
        with self.context.entering_select(node.view_name):
            super().visit_select_query(node)
            prefilter = _resolved_prefilter(node, self.context)
        if prefilter is not None:
            # A PREWHERE that the query writes comes first, so that ClickHouse evaluates it in the written order.
            node.prewhere = prefilter if node.prewhere is None else ast.And(exprs=[node.prewhere, prefilter])

    def visit_field(self, node: ast.Field) -> None:
        pass


def _resolved_prefilter(node: ast.SelectQuery, context: HogQLContext) -> ast.Expr | None:
    select_from = node.select_from
    events_type = select_from.type if select_from is not None else None
    if (
        node.where is None
        or not isinstance(node.type, ast.SelectQueryType)
        or select_from is None
        or not _is_events(events_type)
        # A PREWHERE runs before a join, before FINAL merges the rows of a key, and before ARRAY JOIN gives an array
        # column's name to its elements. Each of these can keep a row that the PREWHERE drops.
        or select_from.next_join is not None
        or select_from.table_final
        or node.array_join_op is not None
    ):
        return None

    for conjunct in top_level_conjuncts(node.where):
        match conjunct:
            case ast.CompareOperation(op=op, left=left, right=right) if op in _PERSON_ID_OPS and _is_override_person_id(
                left, events_type
            ):
                person_ids = [constant.value for constant in extract_uuid_constants(right)]
                if 0 < len(person_ids) <= MAX_PREFILTER_PERSON_IDS:
                    table = get_long_table_name(node.type, events_type)
                    return resolve_types(
                        _person_events(table, person_ids), context, dialect="clickhouse", scopes=[node.type]
                    )
    return None


def _person_events(table: str, person_ids: list[str]) -> ast.Expr:
    return ast.Or(
        exprs=[
            ast.CompareOperation(
                op=ast.CompareOperationOp.In,
                left=ast.Field(chain=[table, "event_person_id"]),
                right=ast.Tuple(exprs=[ast.Constant(value=person_id) for person_id in person_ids]),
            ),
            ast.CompareOperation(
                # The overrides table is a Distributed table, so a plain IN would read it again from every events shard.
                op=ast.CompareOperationOp.GlobalIn,
                left=ast.Field(chain=[table, "distinct_id"]),
                right=ast.SelectQuery(
                    # The table keeps a row per override version, so one distinct_id can appear more than once.
                    distinct=True,
                    select=[ast.Field(chain=["distinct_id"])],
                    select_from=ast.JoinExpr(table=ast.Field(chain=[OVERRIDES_TABLE])),
                    where=ast.CompareOperation(
                        op=ast.CompareOperationOp.In,
                        left=ast.Field(chain=["person_id"]),
                        right=ast.Tuple(exprs=[ast.Constant(value=person_id) for person_id in person_ids]),
                    ),
                ),
            ),
        ]
    )


def _is_events(table_type: ast.Type | None) -> TypeGuard[ast.TableType | ast.TableAliasType]:
    inner = table_type.table_type if isinstance(table_type, ast.TableAliasType) else table_type
    return isinstance(inner, ast.TableType) and isinstance(inner.table, EventsTable)


def _unwrap_hidden_alias(expr: ast.Expr) -> ast.Expr:
    while isinstance(expr, ast.Alias) and expr.hidden:
        expr = expr.expr
    return expr


def _is_override_person_id(expr: ast.Expr, events_type: ast.Type | None) -> bool:
    """True when `expr` is the expansion of `person_id` that `_use_person_id_from_person_overrides` defines."""
    match _unwrap_hidden_alias(expr):
        case ast.Call(
            name="if",
            args=[ast.Call(name="not", args=[ast.Call(name="empty", args=[present])]), corrected, fallback],
        ):
            present_type = _field_type(present)
            corrected_type = _field_type(corrected)
            fallback_type = _field_type(fallback)
            return (
                present_type is not None
                and corrected_type is not None
                and fallback_type is not None
                and present_type.name == "distinct_id"
                and corrected_type.name == "person_id"
                and _is_overrides_join_of(present_type.table_type, events_type)
                and _is_overrides_join_of(corrected_type.table_type, events_type)
                and fallback_type.name == "event_person_id"
                and fallback_type.table_type is events_type
            )
    return False


def _field_type(expr: ast.Expr) -> ast.FieldType | None:
    expr = _unwrap_hidden_alias(expr)
    if isinstance(expr, ast.Field) and isinstance(expr.type, ast.FieldType):
        return expr.type
    return None


def _is_overrides_join_of(table_type: ast.Type, events_type: ast.Type | None) -> bool:
    # The resolver makes a new LazyJoinType for each field that it reads through the join, so compare what the join
    # hangs off and its tag, not the object.
    return (
        isinstance(table_type, ast.LazyJoinType)
        and table_type.lazy_join.resolver == PERSON_DISTINCT_ID_OVERRIDES
        and table_type.table_type is events_type
    )
