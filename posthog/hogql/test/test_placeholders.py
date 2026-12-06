from datetime import timedelta
from itertools import count
from typing import cast

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.errors import QueryError
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.placeholders import find_placeholders, replace_placeholders
from posthog.hogql.printer import to_printed_hogql
from posthog.hogql.visitor import clear_locations

from common.hogvm.python.utils import HogVMException, HogVMMemoryExceededException, HogVMRuntimeExceededException


class TestParser(SimpleTestCase):
    def test_find_placeholders(self):
        expr = parse_expr("{foo} and {bar.bah}")
        self.assertEqual(sorted(find_placeholders(expr).placeholder_fields), sorted([["foo"], ["bar", "bah"]]))

    def test_find_placeholders_bound_filters_call(self):
        # {filters(...)} must count as filters usage; classifying it as a generic expression
        # placeholder would send it to the Hog VM, which has no `filters` function
        expr = parse_expr("{filters(a AS timestamp, b AS 'plan')} and {foo} and {1 + 2}")
        finder = find_placeholders(expr)
        self.assertTrue(finder.has_filters)
        self.assertTrue(finder.has_date_filters)
        self.assertTrue(finder.has_predicate_filters)
        self.assertEqual(finder.placeholder_fields, [["foo"]])
        self.assertEqual(len(finder.placeholder_expressions), 1)

    @parameterized.expand(
        [
            ("filters", True, True),
            ("filters.native(timestamp)", True, True),
            ("filters.previous", True, True),
            ("filters.previous.native(timestamp)", True, True),
            ("filters.previous(timestamp AS timestamp)", True, True),
            ("filters(timestamp AS timestamp)", True, True),
            ("filters.dateRange.from", False, True),
            ("filters.dateRange.to", False, True),
            ("filters.previous.dateRange.from", False, True),
            ("filters.previous.dateRange.to", False, True),
            ("filters(null AS timestamp)", True, False),
            ("filters(event AS 'event')", True, False),
            ("filters.native(null)", True, False),
            ("filters.previous.native(null)", True, False),
            ("filters.previous(null AS timestamp)", True, False),
        ]
    )
    def test_find_placeholders_chain_filters(self, placeholder: str, is_predicate: bool, applies_dates: bool) -> None:
        finder = find_placeholders(parse_select("select 1 from events where {" + placeholder + "}"))
        self.assertTrue(finder.has_filters)
        self.assertTrue(finder.has_date_filters)
        self.assertEqual(finder.has_predicate_filters, is_predicate)
        self.assertEqual(finder.applies_date_range, applies_dates)

    @parameterized.expand([("filters.interval",), ("filters.interval('week')",), ("filters.breakdown(a AS 'plan')",)])
    def test_filter_values_do_not_apply_date_or_property_predicates(self, placeholder: str) -> None:
        finder = find_placeholders(parse_select("SELECT {" + placeholder + "} FROM events"))
        self.assertTrue(finder.has_filters)
        self.assertFalse(finder.has_date_filters)
        self.assertFalse(finder.applies_date_range)
        self.assertFalse(finder.has_predicate_filters)

    @parameterized.expand(
        [
            ("filters",),
            ("filters.dateRange.from",),
            ("filters(event AS 'event')",),
            ("filters.interval('day')",),
        ]
    )
    def test_replace_placeholders_leaves_filters_for_replace_filters(self, placeholder: str) -> None:
        query = cast(ast.SelectQuery, parse_select("select {foo} from events where {" + placeholder + "}"))
        replaced = cast(ast.SelectQuery, replace_placeholders(query, {"foo": ast.Constant(value=1)}))
        self.assertEqual(cast(ast.Constant, replaced.select[0]).value, 1)
        assert replaced.where is not None and query.where is not None
        self.assertEqual(clear_locations(replaced.where), clear_locations(query.where))

    def test_compare_date_applies_the_date_range_without_bounding_the_query(self) -> None:
        finder = find_placeholders(parse_select("SELECT {filters.compareDate(toStartOfDay(timestamp))} FROM events"))
        self.assertTrue(finder.applies_date_range)
        self.assertFalse(finder.has_date_filters)

    def test_find_placeholders_dotted_filters_calls(self):
        # The dotted call forms must count as filters usage too; the Hog VM has no `filters` global.
        # A dotted call on anything else stays an expression placeholder.
        expr = parse_expr("{filters.interval('week')} and {filters.breakdown(a AS 'plan')} and {other.call(1)}")
        finder = find_placeholders(expr)
        self.assertTrue(finder.has_filters)
        # They substitute a value rather than a predicate, so no date range reaches the query.
        self.assertFalse(finder.has_date_filters)
        self.assertEqual(finder.placeholder_fields, [])
        self.assertEqual(len(finder.placeholder_expressions), 1)

    def test_replace_placeholders_simple(self):
        expr = clear_locations(parse_expr("{foo}"))
        self.assertEqual(
            expr,
            ast.Placeholder(expr=ast.Field(chain=["foo"])),
        )
        expr2 = replace_placeholders(expr, {"foo": ast.Constant(value="bar")})
        self.assertEqual(
            expr2,
            ast.Constant(value="bar"),
        )

    @parameterized.expand(
        [
            ("sample_number", "select 1 from events sample {0.1}", ast.SAMPLE_RATIO_ERROR),
            (
                "sample_expression_with_two_operands",
                "select 1 from events sample {sql(1 / 10)}",
                ast.SAMPLE_RATIO_ERROR,
            ),
            (
                "sample_ratio_with_a_text_operand",
                "select 1 from events sample {{'__hx_ast': 'RatioExpr', 'left': {'__hx_ast': 'Constant', 'value': '1'}}}",
                ast.SAMPLE_RATIO_ERROR,
            ),
            (
                "node_with_a_missing_field",
                "select {{'__hx_ast': 'Field'}}",
                "Invalid value of type 'NoneType' for 'Field.chain'",
            ),
        ]
    )
    def test_replace_placeholders_reports_an_invalid_result_as_a_query_error(
        self, _name: str, query: str, message: str
    ) -> None:
        with self.assertRaisesMessage(QueryError, message):
            replace_placeholders(parse_select(query), {})

    def test_replace_placeholders_keeps_null_inside_sql(self) -> None:
        expr = replace_placeholders(parse_expr("{sql(a = NULL)}"), {})
        self.assertEqual(
            clear_locations(expr),
            ast.CompareOperation(
                op=ast.CompareOperationOp.Eq, left=ast.Field(chain=["a"]), right=ast.Constant(value=None)
            ),
        )

    def test_replace_placeholders_error(self):
        expr = ast.Placeholder(expr=ast.Field(chain=["foo"]))
        with self.assertRaises(HogVMException) as context:
            replace_placeholders(expr, {})
        self.assertEqual(
            "Global variable not found: foo",
            str(context.exception),
        )
        with self.assertRaises(HogVMException) as context:
            replace_placeholders(expr, {"bar": ast.Constant(value=123)})
        self.assertEqual(
            "Global variable not found: foo",
            str(context.exception),
        )

    @patch("posthog.hogql.placeholders.MAX_PLACEHOLDER_EXPANSIONS", 3)
    def test_replace_placeholders_caps_expansion_count(self):
        # A low cap keeps the case away from the shared time budget: at the cap it resolves, one past
        # it is rejected.
        at_cap = ast.Array(exprs=[ast.Placeholder(expr=ast.Constant(value=1)) for _ in range(3)])
        resolved = replace_placeholders(at_cap, {})
        self.assertEqual(len(cast(ast.Array, resolved).exprs), 3)

        over_cap = ast.Array(exprs=[ast.Placeholder(expr=ast.Constant(value=1)) for _ in range(4)])
        with self.assertRaises(QueryError):
            replace_placeholders(over_cap, {})

    @patch("posthog.hogql.placeholders.PLACEHOLDER_EXPANSION_BUDGET", timedelta(seconds=0.01))
    def test_replace_placeholders_charges_compilation_to_the_time_budget(self):
        expr = ast.Placeholder(expr=ast.Constant(value=1))
        with patch("posthog.hogql.placeholders.time.monotonic", side_effect=[0.0, 0.05]):
            with self.assertRaises(QueryError) as context:
                replace_placeholders(expr, {})
        self.assertIn("took too long", str(context.exception))

    @parameterized.expand([(100, "{length(range(7))}", 1), (16, "{1}", 2)])
    def test_replace_placeholders_shares_memory(self, budget: int, expression: str, allowed_count: int) -> None:
        allowed = parse_select("SELECT " + ", ".join([expression] * allowed_count))
        oversized = parse_select("SELECT " + ", ".join([expression] * (allowed_count + 1)))
        with patch("posthog.hogql.placeholders.MAX_MEMORY", budget):
            self.assertEqual(len(cast(ast.SelectQuery, replace_placeholders(allowed, {})).select), allowed_count)
            with self.assertRaises(HogVMMemoryExceededException):
                replace_placeholders(oversized, {})
            self.assertEqual(len(cast(ast.SelectQuery, replace_placeholders(allowed, {})).select), allowed_count)

    @patch("posthog.hogql.placeholders.PLACEHOLDER_EXPANSION_BUDGET", timedelta(seconds=1))
    def test_replace_placeholders_shares_deadline(self) -> None:
        query = parse_select("SELECT " + ", ".join(["{1}"] * 100))
        with patch("posthog.hogql.placeholders.time.monotonic", side_effect=count(0.0, 0.01)):
            with self.assertRaises((QueryError, HogVMRuntimeExceededException)):
                replace_placeholders(query, {})

    def test_replace_placeholders_comparison(self):
        expr = clear_locations(parse_expr("timestamp < {timestamp}"))
        self.assertEqual(
            expr,
            ast.CompareOperation(
                op=ast.CompareOperationOp.Lt,
                left=ast.Field(chain=["timestamp"]),
                right=ast.Placeholder(expr=ast.Field(chain=["timestamp"])),
            ),
        )
        expr2 = replace_placeholders(expr, {"timestamp": ast.Constant(value=123)})
        self.assertEqual(
            expr2,
            ast.CompareOperation(
                op=ast.CompareOperationOp.Lt,
                left=ast.Field(chain=["timestamp"]),
                right=ast.Constant(value=123),
            ),
        )

    def test_assert_no_placeholders(self):
        expr = ast.Placeholder(expr=ast.Field(chain=["foo"]))
        with self.assertRaises(HogVMException) as context:
            replace_placeholders(expr, None)
        self.assertEqual(
            "Global variable not found: foo",
            str(context.exception),
        )

    def test_replace_placeholders_with_cte(self):
        expr = cast(ast.SelectQuery, parse_select("with test as (select {foo}) select * from test"))

        assert expr.ctes is not None and expr.ctes["test"] is not None
        assert isinstance(expr.ctes["test"].expr, ast.SelectQuery)
        assert isinstance(expr.ctes["test"].expr.select[0], ast.Placeholder)

        expr2 = cast(ast.SelectQuery, replace_placeholders(expr, {"foo": ast.Constant(value=1)}))

        assert expr2.ctes is not None and expr2.ctes["test"] is not None
        assert isinstance(expr2.ctes["test"].expr, ast.SelectQuery)
        assert isinstance(expr2.ctes["test"].expr.select[0], ast.Constant)


class TestBytecodePlaceholders(BaseTest):
    def _first_select_expr(self, select_query: ast.SelectQuery):
        """Small helper to grab the first expression in the SELECT list."""
        self.assertGreater(len(select_query.select), 0)
        return select_query.select[0]

    def test_numeric_arithmetic_placeholder(self):
        """
        `select {1 + 2}` → constant 3 in the final AST.
        """
        query = cast(ast.SelectQuery, parse_select("SELECT {1 + 2} AS sum"))
        replaced = cast(ast.SelectQuery, replace_placeholders(query, {}))

        first_expr = self._first_select_expr(replaced)
        self.assertIsInstance(first_expr, ast.Alias)
        self.assertIsInstance(first_expr.expr, ast.Constant)
        self.assertEqual(first_expr.expr.value, 3)

        # Finder should report an *expression* placeholder, not a field string.
        finder = find_placeholders(query)
        self.assertTrue(len(finder.placeholder_expressions) > 0)
        self.assertEqual(len(finder.placeholder_fields), 0)

    def test_string_literal_placeholder(self):
        """
        `select {'hello'}` → constant 'hello'.
        """
        query = cast(ast.SelectQuery, parse_select("SELECT {'hello'}"))
        replaced = cast(ast.SelectQuery, replace_placeholders(query, {}))

        first_expr = self._first_select_expr(replaced)
        self.assertIsInstance(first_expr, ast.Constant)
        self.assertEqual(first_expr.value, "hello")

    def test_sql_field_placeholder(self):
        """
        `select {sql(event)}` should yield an AST Field chain ["event"].
        """
        query = cast(
            ast.SelectQuery,
            parse_select("SELECT {sql(event)} FROM events"),
        )
        replaced = cast(ast.SelectQuery, replace_placeholders(query, {}))

        field_expr = self._first_select_expr(replaced)
        self.assertIsInstance(field_expr, ast.Field)
        self.assertEqual(field_expr.chain, ["event"])

    def test_sql_expression_placeholder(self):
        """
        `select {sql(1 + 2)}` stays an AST *expression* (`1 + 2`),
        not a Constant, because sql() returns AST, not a value.
        """
        query = cast(ast.SelectQuery, parse_select("SELECT {sql(1 + 2)}"))
        replaced = cast(ast.SelectQuery, replace_placeholders(query, {}))

        expr = self._first_select_expr(replaced)
        self.assertNotIsInstance(expr, ast.Constant)
        self.assertEqual(to_printed_hogql(expr, team=self.team), "plus(1, 2)")

    def test_immediate_function_placeholder_with_hogqlx(self):
        """
        The complex lambda / JSX example supplied in the prompt should parse
        and substitute to:
          * select[0]  -> HogQLXTag(kind="strong", …)
          * select[1]  -> Constant(2)
          * where      -> Constant(True)
        """

        hogql = """
        SELECT
            {(() -> {
                let a := 'fun';
                return <strong>{sql(event)} ... <blink>{a}</blink></strong>;
            })()},
            {2},
            timestamp
        FROM events
        WHERE {(() -> { return sql(true) })()}
        """

        parsed = cast(ast.SelectQuery, parse_select(hogql))
        replaced = cast(ast.SelectQuery, replace_placeholders(parsed, {}))

        # First SELECT expression: <strong>...</strong>
        first = self._first_select_expr(replaced)
        self.assertIsInstance(first, ast.HogQLXTag)
        self.assertEqual(first.kind, "strong")
        self.assertIsInstance(first.attributes, list)
        self.assertEqual(len(first.attributes), 1)
        elements = first.attributes[0].value
        self.assertEqual(len(elements), 3)
        self.assertIsInstance(elements[0], ast.Field)
        self.assertEqual(elements[0].chain, ["event"])
        self.assertEqual(elements[1], " ... ")
        self.assertIsInstance(elements[2], ast.HogQLXTag)
        self.assertEqual(elements[2].kind, "blink")
        self.assertEqual(elements[2].attributes, [ast.HogQLXAttribute(name="children", value=["fun"])])

        # Second SELECT expression: constant 2
        second = replaced.select[1]
        assert isinstance(second, ast.Constant)
        assert second.value == 2

        # WHERE clause: constant true
        assert isinstance(replaced.where, ast.Constant)
        assert replaced.where.value is True

    def test_find_placeholders_on_expression(self):
        """
        `{1+2}` must be detected as an expression placeholder only.
        """
        expr = parse_expr("{1+2}")
        finder = find_placeholders(expr)
        self.assertTrue(len(finder.placeholder_expressions) > 0)
        self.assertEqual(finder.placeholder_fields, [])

    @parameterized.expand(
        [
            ("sleep_direct", "{sleep(600)}", "sleep"),
            ("run_direct", "{run('SELECT 1')}", "run"),
            ("nested_in_another_call", "{concat(sleep(600))}", "sleep"),
            # Indirect invocations bypass the static name check but must still be rejected at VM
            # dispatch, otherwise the blocking function runs on the request thread.
            ("sleep_expression_call", "{(sleep)(600)}", "sleep"),
            ("run_expression_call", "{(run)('SELECT 1')}", "run"),
            ("sleep_bound_to_local", "{(() -> {let f := sleep; return f(600)})()}", "sleep"),
        ]
    )
    def test_replace_placeholders_rejects_blocking_functions(self, _name, query, fn_name):
        expr = parse_expr(query)
        with self.assertRaises((QueryError, HogVMException)) as context:
            replace_placeholders(expr, {})
        self.assertIn(fn_name, str(context.exception))
