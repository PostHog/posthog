import time
from datetime import timedelta
from typing import Optional

from posthog.hogql import ast
from posthog.hogql.errors import QueryError
from posthog.hogql.utils import deserialize_hx_ast, is_simple_value
from posthog.hogql.visitor import CloningVisitor, TraversingVisitor

from common.hogvm.python.stl import BLOCKING_FUNCTIONS
from common.hogvm.python.utils import MAX_MEMORY

# Placeholder expressions run through the Hog VM on the request thread. Bound the work per query,
# not per expression: one deadline shared across all placeholders, and a cap on how many a single
# query may expand.
MAX_PLACEHOLDER_EXPANSIONS = 1000
PLACEHOLDER_EXPANSION_BUDGET = timedelta(seconds=5)


class FindBlockingCalls(TraversingVisitor):
    def __init__(self):
        super().__init__()
        self.names: set[str] = set()

    def visit_call(self, node: ast.Call):
        if node.name in BLOCKING_FUNCTIONS:
            self.names.add(node.name)
        super().visit_call(node)


def is_filters_placeholder(node: ast.Placeholder) -> bool:
    if node.chain:
        return node.chain[0] == "filters"
    # The column-bound form {filters(expr AS key, ...)} is resolved by replace_filters;
    # classifying it as a generic expression placeholder would send it to the Hog VM instead.
    if isinstance(node.expr, ast.Call):
        return node.expr.name == "filters"
    # Dotted call forms like {filters.interval('week')} and {filters.breakdown(...)} are
    # resolved by replace_filters too.
    return (
        isinstance(node.expr, ast.ExprCall)
        and isinstance(node.expr.expr, ast.Field)
        and bool(node.expr.expr.chain)
        and node.expr.expr.chain[0] == "filters"
    )


def is_filters_predicate_placeholder(node: ast.Placeholder) -> bool:
    if node.chain:
        return node.chain in (["filters"], ["filters", "previous"])
    if isinstance(node.expr, ast.Call):
        return node.expr.name == "filters"
    return (
        isinstance(node.expr, ast.ExprCall)
        and isinstance(node.expr.expr, ast.Field)
        and node.expr.expr.chain in (["filters", "previous"], ["filters", "native"], ["filters", "previous", "native"])
    )


class FindPlaceholders(TraversingVisitor):
    def __init__(self):
        super().__init__()
        self.has_filters = False  # Legacy fallback: treat filters as before
        self.has_predicate_filters = False
        # Predicates and date bounds can constrain the query's range; interval and breakdown values cannot.
        self.has_date_filters = False
        self.placeholder_fields: list[list[str | int]] = []  # Did we find simple fields
        self.placeholder_expressions: list[ast.Expr] = []  # Did we find complex expressions

    def visit_cte(self, node: ast.CTE):
        super().visit(node.expr)

    def visit_placeholder(self, node: ast.Placeholder):
        if not is_filters_placeholder(node):
            if chain := node.chain:
                self.placeholder_fields.append(chain)
            else:
                self.placeholder_expressions.append(node.expr)
            return
        self.has_filters = True
        if is_filters_predicate_placeholder(node):
            self.has_predicate_filters = True
        if is_filters_predicate_placeholder(node) or node.chain in (
            ["filters", "dateRange", "from"],
            ["filters", "dateRange", "to"],
            ["filters", "previous", "dateRange", "from"],
            ["filters", "previous", "dateRange", "to"],
        ):
            self.has_date_filters = True

    @property
    def has_variables(self) -> bool:
        return any(len(chain) > 1 and chain[0] == "variables" for chain in self.placeholder_fields)


def find_placeholders(node: ast.Expr) -> FindPlaceholders:
    finder = FindPlaceholders()
    finder.visit(node)
    return finder


class ReplacePlaceholders(CloningVisitor):
    def __init__(self, placeholders: Optional[dict[str, ast.Expr]]):
        super().__init__()
        self.placeholders = placeholders
        self._expansions = 0
        self._deadline: Optional[float] = None
        self._remaining_memory = MAX_MEMORY

    def visit_placeholder(self, node: ast.Placeholder) -> ast.Expr:
        # avoid circular imports
        from posthog.hogql.compiler.bytecode import create_bytecode

        from common.hogvm.python.execute import execute_bytecode

        if is_filters_placeholder(node) and "filters" not in (self.placeholders or {}):
            return super().visit_placeholder(node)

        if self._deadline is None:
            self._deadline = time.monotonic() + PLACEHOLDER_EXPANSION_BUDGET.total_seconds()

        self._expansions += 1
        if self._expansions > MAX_PLACEHOLDER_EXPANSIONS:
            raise QueryError("This query has too many placeholder expressions to expand. Simplify it and try again.")

        # This bytecode runs on the request thread before access control, so refuse blocking calls.
        # The static check gives a clear early error for the common `fn(...)` form; passing
        # disallowed_functions to the VM is the real guard, catching every indirect call path too.
        finder = FindBlockingCalls()
        finder.visit(node.expr)
        if finder.names:
            disallowed = ", ".join(sorted(finder.names))
            raise QueryError(f"Query placeholders can't use {disallowed}. Remove it and try again.")

        bytecode = create_bytecode(node.expr)

        # Measure after compiling: the traversal and compilation above run on the request thread
        # too, and the VM starts its own clock when called, so a stale value adds their cost on top.
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise QueryError("Expanding this query's placeholders took too long. Simplify it and try again.")

        response = execute_bytecode(
            bytecode.bytecode,
            self.placeholders,
            timeout=timedelta(seconds=remaining),
            disallowed_functions=BLOCKING_FUNCTIONS,
            memory_limit=self._remaining_memory,
        )
        # Charge temporary values too, even when the placeholder returns only a scalar.
        self._remaining_memory -= response.max_memory_used

        if isinstance(response.result, dict) and ("__hx_ast" in response.result or "__hx_tag" in response.result):
            try:
                response.result = deserialize_hx_ast(response.result)
            except ValueError as err:
                raise QueryError(str(err)) from err

        if time.monotonic() >= self._deadline:
            raise QueryError("Expanding this query's placeholders took too long. Simplify it and try again.")

        if (
            isinstance(response.result, ast.Expr)
            or isinstance(response.result, ast.SelectQuery)
            or isinstance(response.result, ast.SelectSetQuery)
            or isinstance(response.result, ast.HogQLXTag)
        ):
            expr = response.result
            expr.start = node.start
            expr.end = node.end
            return expr
        elif is_simple_value(response.result):
            return ast.Constant(value=response.result, start=node.start, end=node.end)
        raise QueryError(
            f"Placeholder returned an unexpected type: {type(response.result).__name__}. "
            "Expected an AST node or a simple value."
        )

    def visit_sample_expr(self, node: ast.SampleExpr) -> ast.SampleExpr:
        sample = super().visit_sample_expr(node)
        # The parser puts a placeholder straight into `sample_value` and `offset_value`. Later passes read `left`
        # and `right` from these two fields without checking the node class, so the node that replaced the
        # placeholder must be a ratio.
        for ratio in (sample.sample_value, sample.offset_value):
            if ratio is not None and not isinstance(ratio, ast.RatioExpr):
                raise QueryError(ast.SAMPLE_RATIO_ERROR)
        return sample


def replace_placeholders(node: ast.Expr, placeholders: Optional[dict[str, ast.Expr]]) -> ast.Expr:
    return ReplacePlaceholders(placeholders).visit(node)
