from datetime import UTC, datetime

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.visitor import clear_locations

from products.data_modeling.backend.facade.contracts import IncrementalFilterError
from products.data_modeling.backend.logic.incremental_filter import (
    GUARD_ALIAS,
    bind_window_start,
    bind_window_start_sql,
    inject_incremental_filter,
    ungrouped_key_rows,
)

SINCE = datetime(2026, 8, 1, tzinfo=UTC)
UNTIL = datetime(2026, 8, 2, tzinfo=UTC)


def _inner_selects(node: ast.Expr) -> list[ast.SelectQuery]:
    """The user's own query, unwrapped from the outer guard."""
    assert isinstance(node, ast.SelectQuery)
    assert node.select_from is not None
    inner = node.select_from.table
    if isinstance(inner, ast.SelectQuery):
        return [inner]
    assert isinstance(inner, ast.SelectSetQuery)
    return [branch for branch in inner.select_queries() if isinstance(branch, ast.SelectQuery)]


def _where_terms(select: ast.SelectQuery) -> list[ast.Expr]:
    if select.where is None:
        return []
    if isinstance(select.where, ast.And):
        return list(select.where.exprs)
    return [select.where]


class TestInjectIncrementalFilter(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "aliased_expression",
                "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day",
                "day",
                "toStartOfDay(timestamp)",
            ),
            (
                "bare_field",
                "SELECT timestamp, uuid FROM events",
                "timestamp",
                "timestamp",
            ),
            (
                "qualified_field",
                "SELECT events.timestamp, events.uuid FROM events",
                "timestamp",
                "events.timestamp",
            ),
        ]
    )
    def test_filters_on_the_key_defining_expression(self, _name: str, query: str, key: str, expected: str) -> None:
        """The predicate has to target the expression, not the alias.

        Filtering `toStartOfDay(timestamp) >= watermark` pulls in every row of every touched day,
        so a grouped bucket is recomputed whole. Filtering the raw timestamp instead would
        recompute a partial day and overwrite the full count with it.
        """
        node = inject_incremental_filter(query, incremental_key=key, since=SINCE)

        (inner,) = _inner_selects(node)
        terms = _where_terms(inner)
        assert len(terms) == 1
        predicate = terms[0]
        assert isinstance(predicate, ast.CompareOperation)
        assert predicate.op == ast.CompareOperationOp.GtEq
        expected_select = parse_select(f"SELECT {expected}")
        assert isinstance(expected_select, ast.SelectQuery)
        assert clear_locations(predicate.left) == clear_locations(expected_select.select[0])
        assert predicate.right == ast.Constant(value=SINCE)

    def test_preserves_an_existing_where(self) -> None:
        node = inject_incremental_filter(
            "SELECT toStartOfDay(timestamp) AS day FROM events WHERE event = 'x' GROUP BY day",
            incremental_key="day",
            since=SINCE,
        )

        (inner,) = _inner_selects(node)
        terms = _where_terms(inner)
        assert len(terms) == 2, "the user's own filter must survive alongside the injected one"

    def test_filters_every_union_branch(self) -> None:
        """A branch without the filter would rescan all of history and write rows outside the window."""
        node = inject_incremental_filter(
            "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day "
            "UNION ALL "
            "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day",
            incremental_key="day",
            since=SINCE,
        )

        branches = _inner_selects(node)
        assert len(branches) == 2
        for branch in branches:
            assert len(_where_terms(branch)) == 1

    def test_wraps_the_result_in_an_output_guard(self) -> None:
        """Belt and braces: even if the pushed-down predicate lands somewhere the planner cannot
        fully honour, no row outside the window can reach the table."""
        node = inject_incremental_filter(
            "SELECT toStartOfDay(timestamp) AS day FROM events GROUP BY day",
            incremental_key="day",
            since=SINCE,
        )

        assert isinstance(node, ast.SelectQuery)
        assert node.select_from is not None
        assert node.select_from.alias == GUARD_ALIAS
        assert node.where == ast.CompareOperation(
            left=ast.Field(chain=[GUARD_ALIAS, "day"]),
            right=ast.Constant(value=SINCE),
            op=ast.CompareOperationOp.GtEq,
        )

    @parameterized.expand([("incremental_run", SINCE), ("outside_a_run", None)])
    def test_binds_the_window_start_placeholder(self, _name: str, since: datetime | None) -> None:
        node = bind_window_start(
            parse_select("SELECT day FROM t WHERE day >= ifNull({incremental_window_start}, '')"), since
        )

        assert isinstance(node, ast.SelectQuery)
        assert node.where is not None
        assert clear_locations(node.where) == ast.CompareOperation(
            left=ast.Field(chain=["day"]),
            right=ast.Call(name="ifNull", args=[ast.Constant(value=since), ast.Constant(value="")]),
            op=ast.CompareOperationOp.GtEq,
        )

    def test_binds_the_placeholder_tokens_in_the_sql_text_and_nothing_else(self) -> None:
        sql = "SELECT day FROM t WHERE day >= ifNull({ incremental_window_start }, '') AND tag = '{incremental_window_start}'"

        assert bind_window_start_sql(sql) == (
            "SELECT day FROM t WHERE day >= ifNull(NULL, '') AND tag = '{incremental_window_start}'"
        )

    def test_leaves_every_other_placeholder_as_it_is(self) -> None:
        node = bind_window_start(parse_select("SELECT day FROM t WHERE x = {other} AND y = {sql(1 + 1)}"), SINCE)

        assert isinstance(node, ast.SelectQuery)
        assert isinstance(node.where, ast.And)
        assert all(
            isinstance(term, ast.CompareOperation) and isinstance(term.right, ast.Placeholder)
            for term in node.where.exprs
        )

    @parameterized.expand(
        [
            ("upper_bound", SINCE, False, "{key} >= {since} AND {key} < {until}"),
            ("null_keys_included", SINCE, True, "({key} >= {since} AND {key} < {until}) OR isNull({key})"),
            ("only_an_upper_bound", None, False, "{key} < {until}"),
        ]
    )
    def test_a_bounded_window_filters_the_source_and_the_guard(
        self, _name: str, since: datetime | None, include_null_keys: bool, expected_template: str
    ) -> None:
        node = inject_incremental_filter(
            "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day",
            incremental_key="day",
            since=since,
            until=UNTIL,
            include_null_keys=include_null_keys,
        )

        def expected(key: ast.Expr) -> ast.Expr:
            bounds = {"key": key, "since": ast.Constant(value=SINCE), "until": ast.Constant(value=UNTIL)}
            return clear_locations(parse_expr(expected_template, placeholders=bounds))

        (inner,) = _inner_selects(node)
        assert inner.where is not None
        assert clear_locations(inner.where) == expected(parse_expr("toStartOfDay(timestamp)"))
        assert isinstance(node, ast.SelectQuery)
        assert node.where is not None
        assert clear_locations(node.where) == expected(ast.Field(chain=[GUARD_ALIAS, "day"]))

    def test_rejects_a_key_the_query_does_not_produce(self) -> None:
        with self.assertRaises(IncrementalFilterError):
            inject_incremental_filter(
                "SELECT event, count() AS c FROM events GROUP BY event",
                incremental_key="day",
                since=SINCE,
            )

    # Regression: `SELECT *` planned incremental (eligibility expands the star) but the filter
    # raised on every run, so the retry silently rebuilt the whole table each time. The star's
    # qualifier must survive into the key: with a join in scope a bare name is ambiguous, and the
    # ambiguity error would fail every incremental run.
    @parameterized.expand(
        [
            ("bare_star", "SELECT * FROM events", ["timestamp"]),
            ("qualified_star", "SELECT e.* FROM events e", ["e", "timestamp"]),
            (
                "joined_qualified_star",
                "SELECT e.* FROM events e JOIN persons p ON e.person_id = p.id",
                ["e", "timestamp"],
            ),
            ("star_union_branch", "SELECT * FROM events UNION ALL SELECT * FROM events", ["timestamp"]),
        ]
    )
    def test_a_star_select_filters_on_the_key_by_name(self, _name: str, query: str, chain: list[str]) -> None:
        node = inject_incremental_filter(query, incremental_key="timestamp", since=SINCE)

        for branch in _inner_selects(node):
            terms = _where_terms(branch)
            assert len(terms) == 1
            predicate = terms[0]
            assert isinstance(predicate, ast.CompareOperation)
            assert clear_locations(predicate.left) == ast.Field(chain=list(chain))
            assert predicate.right == ast.Constant(value=SINCE)


class TestUngroupedKeyRows(SimpleTestCase):
    def test_a_grouped_union_reads_source_rows_inside_the_window(self) -> None:
        node = ungrouped_key_rows(
            "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day HAVING c > 1 "
            "UNION ALL SELECT toStartOfDay(created_at) AS day, uniq(person_id) FROM persons GROUP BY day "
            "ORDER BY day LIMIT 10",
            incremental_key="day",
            until=UNTIL,
        )

        branches = _inner_selects(node)
        assert len(branches) == 2
        for branch in branches:
            assert branch.group_by is None and branch.having is None and branch.limit is None
            assert len(branch.select) == 2
            assert all(not isinstance(item, ast.Call) for item in branch.select)
            assert len(_where_terms(branch)) == 1
