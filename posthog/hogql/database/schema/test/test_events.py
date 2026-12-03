import time

from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.compilation import CompilationBudget, compilation_budget
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import QueryError
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast, prepare_ast_for_printing, print_prepared_ast
from posthog.hogql.printer.enum_arrays import EnumArrayTracker, _ProvenanceResult, _ScopeEnv, _TraversalState
from posthog.hogql.query import execute_hogql_query

from posthog.uuidt import uuid7


class _CountingEnumArrayTracker(EnumArrayTracker):
    def __init__(self, context: HogQLContext) -> None:
        super().__init__(context=context)
        self.check_expr_calls = 0

    def _check_expr(self, expr: ast.Expr, state: _TraversalState, env: _ScopeEnv) -> _ProvenanceResult:
        self.check_expr_calls += 1
        return super()._check_expr(expr, state, env)


class TestEvents(ClickhouseTestMixin, APIBaseTest):
    def test_select_star_from_events(self):
        session_id = str(uuid7())

        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="d1",
            properties={"$current_url": "https://example.com", "$session_id": session_id},
        )

        response = execute_hogql_query(
            parse_select(
                "select * from events",
            ),
            team=self.team,
        )

        self.assertEqual(
            len(response.results or []),
            1,
        )

    @parameterized.expand(
        [
            ("element_access", "elements_chain_elements[1]", "events", "button"),
            (
                "length_guard",
                "if(length(elements_chain_elements) > 0, elements_chain_elements[1], '')",
                "events",
                "button",
            ),
            ("array_element", "arrayElement(elements_chain_elements, 1)", "events", "button"),
            ("array_first_without_match", "arrayFirst(x -> x = 'form', elements_chain_elements)", "events", ""),
            (
                "array_last_with_a_second_array",
                "arrayLast((x, y) -> y = 'none', elements_chain_elements, elements_chain_texts)",
                "events",
                "",
            ),
            ("subquery", "e[1]", "(select event, elements_chain_elements as e from events)", "button"),
            ("array_distinct", "arrayDistinct(elements_chain_elements)[1]", "events", "button"),
            ("array_reverse", "arrayReverse(elements_chain_elements)[1]", "events", "button"),
            ("array_filter", "arrayFilter(x -> x != 'a', elements_chain_elements)[1]", "events", "button"),
            ("array_slice", "arraySlice(elements_chain_elements, 1, 2)[1]", "events", "button"),
            (
                "array_first_over_distinct",
                "arrayFirst(x -> x = 'button', arrayDistinct(elements_chain_elements))",
                "events",
                "button",
            ),
            (
                "subquery_array_distinct",
                "e[1]",
                "(select event, arrayDistinct(elements_chain_elements) as e from events)",
                "button",
            ),
        ]
    )
    def test_reading_one_tag_from_an_event_without_elements(
        self, _name: str, expression: str, source: str, button_value: str
    ) -> None:
        _create_event(
            event="$autocapture",
            team=self.team,
            distinct_id="d1",
            timestamp="2026-01-01T00:00:00Z",
            elements_chain='button.btn:text="Submit"',
        )
        _create_event(event="$pageview", team=self.team, distinct_id="d1", timestamp="2026-01-01T00:01:00Z")

        response = execute_hogql_query(
            f"select event, {expression} as tag from {source}",
            team=self.team,
        )

        self.assertCountEqual(response.results, [("$autocapture", button_value), ("$pageview", "")])

    def test_enclosing_lambda_named_enum_item_avoids_collision(self) -> None:
        _create_event(
            event="$autocapture",
            team=self.team,
            distinct_id="d1",
            timestamp="2026-01-01T00:00:00Z",
            elements_chain='button.btn:text="Submit"',
        )
        _create_event(event="$pageview", team=self.team, distinct_id="d1", timestamp="2026-01-01T00:01:00Z")

        map_response = execute_hogql_query(
            "SELECT event, arrayMap(enum_item -> elements_chain_elements[enum_item], [1]) AS tags FROM events",
            team=self.team,
        )
        self.assertCountEqual(map_response.results, [("$autocapture", ["button"]), ("$pageview", [""])])
        assert map_response.clickhouse is not None
        assert "enum_item_1 -> toString(enum_item_1)" in map_response.clickhouse

        first_response = execute_hogql_query(
            "SELECT event, arrayFirst(enum_item -> elements_chain_elements[1] = enum_item, ['button']) AS tag FROM events",
            team=self.team,
        )
        self.assertCountEqual(first_response.results, [("$autocapture", "button"), ("$pageview", "")])
        assert first_response.clickhouse is not None
        assert "enum_item_1 -> toString(enum_item_1)" in first_response.clickhouse

    def test_array_slice_ast_unwraps_enum_array(self) -> None:
        query = ast.SelectQuery(
            select=[
                ast.ArrayAccess(
                    array=ast.ArraySlice(
                        array=ast.Field(chain=["elements_chain_elements"]),
                        start_expr=ast.Constant(value=1),
                        end_expr=ast.Constant(value=2),
                    ),
                    property=ast.Constant(value=1),
                )
            ],
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
        )
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
        )
        sql, _ = prepare_and_print_ast(query, context=context, dialect="clickhouse")
        assert "arrayMap(enum_item -> toString(enum_item), arraySlice(events.elements_chain_elements," in sql

    def test_saved_view_unwraps_enum_array(self) -> None:
        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

        _create_event(
            event="$autocapture",
            team=self.team,
            distinct_id="d1",
            timestamp="2026-01-01T00:00:00Z",
            elements_chain='button.btn:text="Submit"',
        )
        _create_event(event="$pageview", team=self.team, distinct_id="d1", timestamp="2026-01-01T00:01:00Z")
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="saved_events",
            query={"kind": "HogQLQuery", "query": "SELECT event, elements_chain_elements FROM events"},
            columns={"event": "String", "elements_chain_elements": "Array(String)"},
            created_by=self.user,
        )

        response = execute_hogql_query(
            "SELECT event, elements_chain_elements[1] AS tag FROM saved_events",
            team=self.team,
        )
        self.assertCountEqual(response.results, [("$autocapture", "button"), ("$pageview", "")])

    @parameterized.expand(
        [
            (
                "subquery",
                False,
                """
                    SELECT [7] AS numbers, [] AS tags
                    UNION ALL
                    SELECT [8] AS more_numbers, elements_chain_elements AS numbers FROM events
                """,
            ),
            (
                "cte",
                True,
                """
                    SELECT [7] AS numbers, [] AS tags
                    UNION ALL
                    SELECT [8] AS more_numbers, elements_chain_elements AS numbers FROM events
                """,
            ),
            (
                "subquery_unaliased_branch",
                False,
                """
                    SELECT [7] AS numbers, [] AS tags
                    UNION ALL
                    SELECT [8], elements_chain_elements FROM events
                """,
            ),
            (
                "cte_unaliased_branch",
                True,
                """
                    SELECT [7] AS numbers, [] AS tags
                    UNION ALL
                    SELECT [8], elements_chain_elements FROM events
                """,
            ),
            (
                "nested_union_unaliased_branch",
                False,
                """
                    (SELECT [7] AS numbers, [] AS tags UNION ALL SELECT [9], [] FROM events)
                    UNION ALL
                    SELECT [8], elements_chain_elements FROM events
                """,
            ),
        ]
    )
    def test_union_matches_the_element_array_by_position(self, _name: str, use_cte: bool, source: str) -> None:
        _create_event(event="$pageview", team=self.team, distinct_id="visitor")
        select = "SELECT numbers[1], tags[1]"
        response = execute_hogql_query(
            f"WITH u AS ({source}) {select} FROM u" if use_cte else f"{select} FROM ({source})",
            team=self.team,
        )
        expected = [(7, ""), (8, ""), (9, "")] if "nested_union" in _name else [(7, ""), (8, "")]
        self.assertCountEqual(response.results, expected)

    @parameterized.expand(
        [
            (
                "same_select_alias",
                "SELECT arrayDistinct(elements_chain_elements) AS e, e[1] FROM events",
                [("button",), ("",)],
            ),
            (
                "same_select_alias_array_first",
                "SELECT arrayDistinct(elements_chain_elements) AS e, arrayFirst(x -> x = 'button', e) FROM events",
                [("button",), ("",)],
            ),
            (
                "chained_same_select_aliases",
                "SELECT b[1] FROM (SELECT arrayDistinct(elements_chain_elements) AS a, a AS b FROM events)",
                [("button",), ("",)],
            ),
            (
                "subquery_alias_and_bare_field",
                "SELECT x[1] FROM (SELECT arrayDistinct(elements_chain_elements) AS x, x FROM events)",
                [("button",), ("",)],
            ),
            (
                "scalar_subquery",
                "SELECT (SELECT elements_chain_elements FROM events ORDER BY event ASC LIMIT 1)[1]",
                [("button",)],
            ),
            (
                "scalar_subquery_union",
                "SELECT (SELECT elements_chain_elements FROM events WHERE event = '$autocapture' UNION ALL SELECT ['a'] WHERE 0)[1]",
                [("button",)],
            ),
            (
                "scalar_cte_transformed",
                "WITH (SELECT arrayDistinct(elements_chain_elements) FROM events ORDER BY event ASC LIMIT 1) AS e SELECT e[1]",
                [("button",)],
            ),
            (
                "scalar_cte_union",
                "WITH (SELECT elements_chain_elements FROM events WHERE event = '$autocapture' UNION ALL SELECT ['a'] WHERE 0) AS x SELECT x[1]",
                [("button",)],
            ),
            (
                "scalar_cte_chained_expr",
                "WITH (SELECT arrayDistinct(elements_chain_elements) FROM events ORDER BY event ASC LIMIT 1) AS a, arrayReverse(a) AS b SELECT b[1]",
                [("button",)],
            ),
            ("reverse_func", "SELECT reverse(elements_chain_elements)[1] FROM events", [("button",), ("",)]),
            (
                "case_with_expression",
                "SELECT (CASE event WHEN '$autocapture' THEN elements_chain_elements ELSE ['fallback'] END)[1] FROM events",
                [("button",), ("fallback",)],
            ),
            (
                "any_aggregate",
                "SELECT any(elements_chain_elements)[1] FROM events GROUP BY event",
                [("button",), ("",)],
            ),
            (
                "any_last_aggregate",
                "SELECT anyLast(elements_chain_elements)[1] FROM events GROUP BY event",
                [("button",), ("",)],
            ),
            (
                "arg_min_aggregate",
                "SELECT argMin(elements_chain_elements, timestamp)[1] FROM events GROUP BY event",
                [("button",), ("",)],
            ),
            (
                "arg_max_aggregate",
                "SELECT argMax(elements_chain_elements, timestamp)[1] FROM events GROUP BY event",
                [("button",), ("",)],
            ),
        ]
    )
    def test_enum_array_unwrapping_across_aliases_subqueries_and_functions(
        self, _name: str, query: str, expected: list[tuple[str, ...]] | None
    ) -> None:
        _create_event(
            event="$autocapture",
            team=self.team,
            distinct_id="d1",
            timestamp="2026-01-01T00:00:00Z",
            elements_chain='button.btn:text="Submit"',
        )
        _create_event(event="$pageview", team=self.team, distinct_id="d1", timestamp="2026-01-01T00:01:00Z")

        response = execute_hogql_query(query, team=self.team)
        assert response.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item)," in response.clickhouse
        if expected is not None:
            if _name == "same_select_alias" or _name == "same_select_alias_array_first":
                self.assertCountEqual([row[1:] for row in response.results], expected)
            else:
                self.assertCountEqual(response.results, expected)

    def test_same_select_alias_in_where_and_order_by_unwraps_enum_array(self) -> None:
        _create_event(
            event="$autocapture",
            team=self.team,
            distinct_id="d1",
            timestamp="2026-01-01T00:00:00Z",
            elements_chain='button.btn:text="Submit"',
        )
        _create_event(event="$pageview", team=self.team, distinct_id="d1", timestamp="2026-01-01T00:01:00Z")

        where_response = execute_hogql_query(
            "SELECT arrayDistinct(elements_chain_elements) AS e, event FROM events WHERE e[1] = 'button'",
            team=self.team,
        )
        assert where_response.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item), e)[1]" in where_response.clickhouse
        self.assertEqual([row[1] for row in where_response.results], ["$autocapture"])

        order_response = execute_hogql_query(
            "SELECT arrayDistinct(elements_chain_elements) AS e, event FROM events ORDER BY e[1] DESC",
            team=self.team,
        )
        assert order_response.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item), e)[1]" in order_response.clickhouse
        self.assertEqual([row[1] for row in order_response.results], ["$autocapture", "$pageview"])

    def test_print_prepared_ast_with_stack_unwraps_enum_array(self) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
        )
        prepared_same_select = prepare_ast_for_printing(
            parse_select("SELECT arrayDistinct(elements_chain_elements) AS e, e[1] FROM events"),
            context=context,
            dialect="clickhouse",
        )
        assert isinstance(prepared_same_select, ast.SelectQuery)
        sql_same_select = print_prepared_ast(
            prepared_same_select.select[1], context=context, dialect="clickhouse", stack=[prepared_same_select]
        )
        assert "arrayMap(enum_item -> toString(enum_item), e)[1]" in sql_same_select

        prepared_subquery = prepare_ast_for_printing(
            parse_select("SELECT e[1] FROM (SELECT arrayDistinct(elements_chain_elements) AS e FROM events)"),
            context=context,
            dialect="clickhouse",
        )
        assert isinstance(prepared_subquery, ast.SelectQuery)
        sql_subquery = print_prepared_ast(
            prepared_subquery.select[0], context=context, dialect="clickhouse", stack=[prepared_subquery]
        )
        assert "arrayMap(enum_item -> toString(enum_item)," in sql_subquery

    def test_deep_nested_and_cte_diamond_provenance_is_linear_and_bounded(self) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
        )

        # 25 layers of arrayIntersect(a, a) over a non-enum array forces exhaustive negative traversal.
        nested_sql = "SELECT ['x'] AS a FROM events"
        for _ in range(25):
            nested_sql = f"SELECT arrayIntersect(a, a) AS a FROM ({nested_sql})"
        nested_sql = f"SELECT a[1] FROM ({nested_sql})"
        start = time.monotonic()
        printed_nested, _ = prepare_and_print_ast(parse_select(nested_sql), context=context, dialect="clickhouse")
        assert time.monotonic() - start < 2.0
        assert "arrayMap(enum_item -> toString(enum_item)," not in printed_nested

        # 20-layer CTE/UNION diamond over a non-enum array.
        ctes = ["c0 AS (SELECT ['x'] AS a FROM events)"]
        for idx in range(1, 21):
            prev = f"c{idx - 1}"
            ctes.append(f"c{idx} AS (SELECT a FROM {prev} UNION ALL SELECT a FROM {prev})")
        diamond_sql = f"WITH {', '.join(ctes)} SELECT a[1] FROM c20"
        start = time.monotonic()
        printed_diamond, _ = prepare_and_print_ast(parse_select(diamond_sql), context=context, dialect="clickhouse")
        assert time.monotonic() - start < 2.0
        assert "arrayMap(enum_item -> toString(enum_item)," not in printed_diamond

        # Compilation budget deadline is enforced during provenance recursion.
        prepared = prepare_ast_for_printing(parse_select(nested_sql), context=context, dialect="clickhouse")
        assert isinstance(prepared, ast.SelectQuery)
        tracker = EnumArrayTracker(context=context, stack=[prepared])
        expired_budget = CompilationBudget()
        expired_budget.deadline = time.monotonic() - 1.0
        token = compilation_budget.set(expired_budget)
        try:
            with self.assertRaises(QueryError):
                tracker.is_enum_array_expr(prepared.select[0], [prepared])
        finally:
            compilation_budget.reset(token)

    def test_cycle_truncated_branch_does_not_poison_memo_cache(self) -> None:
        database = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            database=database,
            enable_select_queries=True,
        )
        # Graph: q_a.x -> (q_b.x, elements_chain_elements), q_b.x -> (q_a.x, ['non_enum']).
        # Visiting q_a.x reaches q_b.x, hits active cycle at q_a.x, and must NOT cache q_b.x = False.
        events_type = ast.TableType(table=database.get_table("events"))
        q_a_type = ast.SelectQueryType()
        q_b_type = ast.SelectQueryType()
        q_a_type.columns["x"] = ast.FieldType(name="x", table_type=q_b_type)
        q_b_type.columns["x"] = ast.FieldType(name="x", table_type=q_a_type)

        q_a_node = ast.SelectQuery(
            type=q_a_type,
            select=[
                ast.Alias(
                    alias="x",
                    expr=ast.Call(
                        name="arrayIntersect",
                        args=[
                            ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=q_b_type)),
                            ast.Field(
                                chain=["elements_chain_elements"],
                                type=ast.FieldType(name="elements_chain_elements", table_type=events_type),
                            ),
                        ],
                    ),
                )
            ],
        )
        q_b_node = ast.SelectQuery(
            type=q_b_type,
            select=[
                ast.Alias(
                    alias="x",
                    expr=ast.Call(
                        name="arrayIntersect",
                        args=[
                            ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=q_a_type)),
                            ast.Constant(value=["non_enum"]),
                        ],
                    ),
                )
            ],
        )

        tracker = EnumArrayTracker(context=context)
        tracker.register_query_node(q_a_node)
        tracker.register_query_node(q_b_node)

        assert tracker.is_enum_array_expr(ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=q_a_type)))
        assert tracker.is_enum_array_expr(ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=q_b_type)))

    def test_lexical_cte_scoping_and_inline_aliases(self) -> None:
        _create_event(
            event="$autocapture",
            team=self.team,
            distinct_id="d1",
            timestamp="2026-01-01T00:00:00Z",
            elements_chain='button.btn:text="Submit"',
        )
        _create_event(event="$pageview", team=self.team, distinct_id="d1", timestamp="2026-01-01T00:01:00Z")

        # Subquery CTE captures outer enum scalar CTE even when queried under a shadowing inner scalar CTE.
        # ORDER BY event DESC selects the empty-chain $pageview row so unwrapped outer col[1] would fail in ClickHouse.
        outer_enum_inner_plain = execute_hogql_query(
            """
            WITH
                (SELECT elements_chain_elements FROM events ORDER BY event DESC LIMIT 1) AS outer_x,
                cte AS (SELECT outer_x AS col FROM events)
            SELECT
                (WITH ['plain'] AS outer_x SELECT col[1] FROM cte LIMIT 1),
                col[1]
            FROM cte
            LIMIT 1
            """,
            team=self.team,
        )
        assert outer_enum_inner_plain.clickhouse is not None
        assert outer_enum_inner_plain.clickhouse.count("arrayMap(enum_item -> toString(enum_item),") == 2
        self.assertEqual(outer_enum_inner_plain.results, [("plain", "")])

        # Reverse shadowing: subquery CTE captures outer plain scalar CTE; inner enum scalar CTE must not leak.
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
        )
        outer_plain_inner_enum_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH
                    ['plain'] AS outer_x,
                    cte AS (SELECT outer_x AS col FROM events)
                SELECT
                    (WITH (SELECT elements_chain_elements FROM events ORDER BY event ASC LIMIT 1) AS outer_x SELECT col[1] FROM cte LIMIT 1),
                    col[1]
                FROM cte
                LIMIT 1
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert "arrayMap(enum_item -> toString(enum_item)," not in outer_plain_inner_enum_sql

        # Self-shadowing scalar CTE resolves against the outer scalar CTE.
        self_shadow = execute_hogql_query(
            """
            WITH (SELECT elements_chain_elements FROM events ORDER BY event ASC LIMIT 1) AS x
            SELECT (WITH arrayDistinct(x) AS x SELECT x[1] FROM events LIMIT 1)
            FROM events
            LIMIT 1
            """,
            team=self.team,
        )
        assert self_shadow.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item)," in self_shadow.clickhouse
        self.assertEqual(self_shadow.results, [("button",)])

        # Inline non-top-level alias of a transformed enum array wraps both occurrences.
        inline_positive = execute_hogql_query(
            "SELECT (arrayDistinct(elements_chain_elements) AS x)[1], x[1] FROM events",
            team=self.team,
        )
        assert inline_positive.clickhouse is not None
        assert inline_positive.clickhouse.count("arrayMap(enum_item -> toString(enum_item),") == 2
        self.assertCountEqual(inline_positive.results, [("button", "button"), ("", "")])

        inline_negative_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH (SELECT elements_chain_elements FROM events ORDER BY event ASC LIMIT 1) AS x
                SELECT (['plain'] AS x)[1], x[1] FROM events LIMIT 1
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert "arrayMap(enum_item -> toString(enum_item)," not in inline_negative_sql

        inline_subquery_negative = execute_hogql_query(
            """
            WITH (SELECT elements_chain_elements FROM events ORDER BY event ASC LIMIT 1) AS x
            SELECT a, b FROM (SELECT (['plain'] AS x)[1] AS a, x[1] AS b FROM events LIMIT 1)
            """,
            team=self.team,
        )
        assert inline_subquery_negative.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item)," not in inline_subquery_negative.clickhouse
        self.assertEqual(inline_subquery_negative.results, [("plain", "plain")])

        lambda_inline_negative_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH (SELECT elements_chain_elements FROM events ORDER BY event ASC LIMIT 1) AS y
                SELECT arrayMap(arr -> tuple((arr AS y)[1], y[1]), [['a', 'b']])
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert "arrayMap(enum_item -> toString(enum_item)," not in lambda_inline_negative_sql

    def test_nested_union_with_scoping_does_not_leak_or_drop_ctes(self) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
        )

        # Parenthesized left union WITH must not leak onto outer subsequent union branch.
        left_union_direct_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH ['plain'] AS x
                SELECT c FROM (
                    (
                        WITH (SELECT elements_chain_elements FROM events LIMIT 1) AS x
                        SELECT ['a'][1] AS c FROM events
                        UNION ALL
                        SELECT ['b'][1] AS c FROM events
                    )
                    UNION ALL
                    SELECT x[1] AS c FROM events
                )
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert "arrayMap(enum_item -> toString(enum_item)," not in left_union_direct_sql

        left_union_outer_index_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH ['plain'] AS x
                SELECT c[1] FROM (
                    (
                        WITH (SELECT elements_chain_elements FROM events LIMIT 1) AS x
                        SELECT ['a'] AS c FROM events
                        UNION ALL
                        SELECT ['b'] AS c FROM events
                    )
                    UNION ALL
                    SELECT x AS c FROM events
                )
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert "arrayMap(enum_item -> toString(enum_item)," not in left_union_outer_index_sql

        # Right-nested union WITH must propagate to its own subsequent branch and shadow outer enum CTE.
        right_union_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH (SELECT elements_chain_elements FROM events LIMIT 1) AS x
                SELECT c[1] FROM (
                    SELECT ['a'] AS c FROM events
                    UNION ALL
                    (
                        WITH ['plain'] AS x
                        SELECT ['b'] AS c FROM events
                        UNION ALL
                        SELECT (WITH arrayDistinct(x) AS y SELECT y) AS c FROM events
                    )
                )
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert "arrayMap(enum_item -> toString(enum_item)," not in right_union_sql

    def test_dag_above_negative_cycle_stays_linear(self) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
        )

        # Synthetic 2-node negative cycle (c0 <-> c0_peer) beneath a 20-layer doubling DAG.
        c0_type = ast.SelectQueryType()
        c0_peer_type = ast.SelectQueryType()
        c0_type.columns["x"] = ast.FieldType(name="x", table_type=c0_peer_type)
        c0_peer_type.columns["x"] = ast.FieldType(name="x", table_type=c0_type)
        nodes: list[ast.SelectQuery] = [
            ast.SelectQuery(
                type=c0_type,
                select=[
                    ast.Alias(
                        alias="x",
                        expr=ast.Call(
                            name="arrayIntersect",
                            args=[
                                ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=c0_peer_type)),
                                ast.Constant(value=["plain"]),
                            ],
                        ),
                    )
                ],
            ),
            ast.SelectQuery(
                type=c0_peer_type,
                select=[
                    ast.Alias(
                        alias="x",
                        expr=ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=c0_type)),
                    )
                ],
            ),
        ]

        prev_type = c0_type
        for _ in range(20):
            layer_type = ast.SelectQueryType()
            layer_type.columns["x"] = ast.FieldType(name="x", table_type=prev_type)
            nodes.append(
                ast.SelectQuery(
                    type=layer_type,
                    select=[
                        ast.Alias(
                            alias="x",
                            expr=ast.Call(
                                name="arrayConcat",
                                args=[
                                    ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=prev_type)),
                                    ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=prev_type)),
                                ],
                            ),
                        )
                    ],
                )
            )
            prev_type = layer_type

        tracker = _CountingEnumArrayTracker(context=context)
        for node in nodes:
            tracker.register_query_node(node)

        assert not tracker.is_enum_array_expr(
            ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=prev_type))
        )
        assert tracker.check_expr_calls < 200

    def test_array_join_shadows_outer_enum_cte_without_wrapping(self) -> None:
        _create_event(
            event="$autocapture",
            team=self.team,
            distinct_id="d1",
            timestamp="2026-01-01T00:00:00Z",
            elements_chain='button.btn:text="Submit"',
        )

        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
        )
        same_level_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH (SELECT arrayDistinct(elements_chain_elements) FROM events LIMIT 1) AS x
                SELECT x[1]
                FROM events
                ARRAY JOIN [[1, 2]] AS x
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert "arrayMap(enum_item -> toString(enum_item)," not in same_level_sql

        response = execute_hogql_query(
            """
            WITH (SELECT arrayDistinct(elements_chain_elements) FROM events LIMIT 1) AS x
            SELECT tag
            FROM (
                SELECT x[1] AS tag
                FROM events
                ARRAY JOIN [[1, 2]] AS x
            )
            """,
            team=self.team,
        )
        assert response.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item)," not in response.clickhouse
        self.assertEqual(response.results, [(1,)])

    def test_predicate_pushdown_stale_alias_shadows_outer_cte(self) -> None:
        _create_event(event="$pageview", team=self.team, distinct_id="d1", timestamp="2026-01-01T00:01:00Z")

        wrapped_response = execute_hogql_query(
            """
            WITH ['plain'] AS e
            SELECT tag
            FROM (
                SELECT elements_chain_elements AS e, e[1] AS tag
                FROM events
                LEFT JOIN (SELECT 'a' AS k) AS j ON events.event = j.k
                WHERE events.event = '$pageview'
                LIMIT 10
            )
            """,
            team=self.team,
        )
        assert wrapped_response.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item)," in wrapped_response.clickhouse
        self.assertEqual(wrapped_response.results, [("",)])

        unwrapped_response = execute_hogql_query(
            """
            WITH (SELECT elements_chain_elements FROM events LIMIT 1) AS e
            SELECT tag
            FROM (
                SELECT elements_chain_texts AS e, e[1] AS tag
                FROM events
                LEFT JOIN (SELECT 'a' AS k) AS j ON events.event = j.k
                WHERE events.event = '$pageview'
                LIMIT 10
            )
            """,
            team=self.team,
        )
        assert unwrapped_response.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item)," not in unwrapped_response.clickhouse
        self.assertEqual(unwrapped_response.results, [("",)])

    def test_select_set_query_limit_and_offset_use_post_initial_ctes(self) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
        )

        root_limit_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH (SELECT arrayDistinct(elements_chain_elements) FROM events LIMIT 1) AS x
                (SELECT 1 UNION ALL SELECT 2)
                LIMIT if(x[1] = 'button', 1, 2)
                OFFSET if(x[1] = 'button', 1, 0)
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert root_limit_sql.count("arrayMap(enum_item -> toString(enum_item),") == 2

        shadowed_to_enum_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH ['plain'] AS x
                SELECT n
                FROM (
                    WITH (SELECT arrayDistinct(elements_chain_elements) FROM events LIMIT 1) AS x
                    (SELECT 1 AS n UNION ALL SELECT 2 AS n)
                    LIMIT if(x[1] = 'button', 1, 2)
                    OFFSET if(x[1] = 'button', 1, 0)
                )
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert shadowed_to_enum_sql.count("arrayMap(enum_item -> toString(enum_item),") == 2

        shadowed_to_plain_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH (SELECT elements_chain_elements FROM events LIMIT 1) AS x
                SELECT n
                FROM (
                    WITH ['plain'] AS x
                    (SELECT 1 AS n UNION ALL SELECT 2 AS n)
                    LIMIT if(x[1] = 'button', 1, 2)
                    OFFSET if(x[1] = 'button', 1, 0)
                )
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert "arrayMap(enum_item -> toString(enum_item)," not in shadowed_to_plain_sql

        left_union_isolated_sql, _ = prepare_and_print_ast(
            parse_select(
                """
                WITH ['plain'] AS x
                SELECT n
                FROM (
                    (
                        WITH (SELECT elements_chain_elements FROM events LIMIT 1) AS x
                        SELECT 1 AS n
                        UNION ALL
                        SELECT 2 AS n
                    )
                    UNION ALL
                    SELECT 3 AS n
                    LIMIT if(x[1] = 'button', 1, 2)
                )
                """
            ),
            context=context,
            dialect="clickhouse",
        )
        assert "arrayMap(enum_item -> toString(enum_item)," not in left_union_isolated_sql

    def test_intra_scc_diamond_dag_stays_linear(self) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
        )

        depth = 16
        node_types = [ast.SelectQueryType() for _ in range(depth)]
        nodes: list[ast.SelectQuery] = []
        for idx in range(depth):
            next_type = node_types[(idx + 1) % depth]
            node_types[idx].columns["x"] = ast.FieldType(name="x", table_type=next_type)
            if idx < depth - 1:
                expr: ast.Expr = ast.Call(
                    name="arrayConcat",
                    args=[
                        ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=next_type)),
                        ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=next_type)),
                    ],
                )
            else:
                expr = ast.Call(
                    name="arrayIntersect",
                    args=[
                        ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=next_type)),
                        ast.Constant(value=["plain"]),
                    ],
                )
            nodes.append(ast.SelectQuery(type=node_types[idx], select=[ast.Alias(alias="x", expr=expr)]))

        tracker = _CountingEnumArrayTracker(context=context)
        for node in nodes:
            tracker.register_query_node(node)

        assert not tracker.is_enum_array_expr(
            ast.Field(chain=["x"], type=ast.FieldType(name="x", table_type=node_types[0]))
        )
        assert tracker.check_expr_calls < 150

    def test_subquery_column_aliases_preserve_enum_provenance(self) -> None:
        _create_event(
            event="$autocapture",
            team=self.team,
            distinct_id="d1",
            timestamp="2026-01-01T00:00:00Z",
            elements_chain='button.btn:text="Submit"',
        )
        _create_event(event="$pageview", team=self.team, distinct_id="d1", timestamp="2026-01-01T00:01:00Z")

        cte_rename = execute_hogql_query(
            """
            WITH (SELECT elements_chain_elements FROM events ORDER BY event DESC LIMIT 1) AS x
            SELECT y[1] FROM (SELECT x FROM events LIMIT 1) AS sub(y)
            """,
            team=self.team,
        )
        assert cte_rename.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item)," in cte_rename.clickhouse
        self.assertEqual(cte_rename.results, [("",)])

        cte_same_name = execute_hogql_query(
            """
            WITH (SELECT elements_chain_elements FROM events ORDER BY event DESC LIMIT 1) AS x
            SELECT x[1] FROM (SELECT x FROM events LIMIT 1) AS sub(x)
            """,
            team=self.team,
        )
        assert cte_same_name.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item)," in cte_same_name.clickhouse
        self.assertEqual(cte_same_name.results, [("",)])

        shared_alias_type = execute_hogql_query(
            "SELECT a[1], b[1] FROM (SELECT arrayDistinct(elements_chain_elements) AS a, a FROM events) AS sub(a, b)",
            team=self.team,
        )
        assert shared_alias_type.clickhouse is not None
        assert shared_alias_type.clickhouse.count("arrayMap(enum_item -> toString(enum_item),") == 2
        self.assertCountEqual(shared_alias_type.results, [("button", "button"), ("", "")])

        swapped_non_enum = execute_hogql_query(
            "SELECT elements_chain_elements[1] FROM (SELECT [1, 2] AS y, elements_chain_elements FROM events) AS sub(elements_chain_elements, z)",
            team=self.team,
        )
        assert swapped_non_enum.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item)," not in swapped_non_enum.clickhouse
        self.assertEqual(swapped_non_enum.results, [(1,), (1,)])

        swapped_enum = execute_hogql_query(
            "SELECT elements_chain_texts[1] FROM (SELECT elements_chain_elements AS y, elements_chain_texts FROM events) AS sub(elements_chain_texts, z)",
            team=self.team,
        )
        assert swapped_enum.clickhouse is not None
        assert "arrayMap(enum_item -> toString(enum_item)," in swapped_enum.clickhouse
        self.assertCountEqual(swapped_enum.results, [("button",), ("",)])
