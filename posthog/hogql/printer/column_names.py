from posthog.hogql import ast
from posthog.hogql.constants import HogQLDialect
from posthog.hogql.context import HogQLContext
from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.escape_sql import safe_identifier
from posthog.hogql.printer.hogql import HogQLPrinter
from posthog.hogql.printer.trino_hogql import TrinoHogQLPrinter


def generated_column_name(expr: ast.Expr, context: HogQLContext, dialect: HogQLDialect) -> str | None:
    """The name of a SELECT column that has no alias and is not a field: its own HogQL text.

    The resolver puts this name in `SelectQueryType.columns` and the ClickHouse printer emits it as the
    column's alias. Both must call this function, because an outer query (`SELECT *`, a CTE column, a view)
    reads the column by this name, and ClickHouse would otherwise name the column after its own SQL text.

    The printer calls this after property swapping, so an expression that reads a typed property has a
    different text there than at resolve time. An outer query cannot read such a column by name.
    """
    if isinstance(expr, ast.Alias | ast.Field | ast.PropertyAccess):
        return None
    if isinstance(expr, ast.SelectQuery | ast.SelectSetQuery):
        return None
    # A constant already has a stable name in ClickHouse. Naming it would copy the value into the SQL text
    # that should only carry it as a bound parameter.
    if isinstance(expr, ast.Constant):
        return None
    printer = TrinoHogQLPrinter if dialect == "trino" else HogQLPrinter
    with context.timings.measure("printer"):
        try:
            return safe_identifier(printer(context=context).visit(expr))
        except BaseHogQLError:
            # A call has always raised here, for example when it exceeds the printed-size budget.
            # Other expressions were never named before, so one that has no HogQL text stays unnamed.
            if isinstance(expr, ast.Call) or isinstance(expr.type, ast.CallType):
                raise
            return None
