from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.query import execute_hogql_query

from posthog.uuidt import uuid7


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
            ("reverse", "reverse(elements_chain_elements)[1]", "events", "button"),
            ("array_filter", "arrayFilter(x -> x != 'a', elements_chain_elements)[1]", "events", "button"),
            ("array_map_identity", "arrayMap(x -> x, elements_chain_elements)[1]", "events", "button"),
            ("array_slice", "arraySlice(elements_chain_elements, 1, 2)[1]", "events", "button"),
            ("if_with_empty_array", "if(event = '$autocapture', elements_chain_elements, [])[1]", "events", "button"),
            ("coalesce_with_null", "coalesce(NULL, elements_chain_elements)[1]", "events", "button"),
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

        response = execute_hogql_query(
            "SELECT event, arrayMap(enum_item -> elements_chain_elements[enum_item], [1]) AS tags FROM events",
            team=self.team,
        )
        self.assertCountEqual(response.results, [("$autocapture", ["button"]), ("$pageview", [""])])
        assert response.clickhouse is not None
        assert "enum_item_1 -> toString(enum_item_1)" in response.clickhouse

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
                "chained_aliases",
                "SELECT b[1] FROM (SELECT arrayDistinct(elements_chain_elements) AS a, a AS b FROM events)",
                [("button",), ("",)],
            ),
            (
                "same_select_where",
                "SELECT arrayDistinct(elements_chain_elements) AS e, event FROM events WHERE e[1] = 'button'",
                [("$autocapture",)],
            ),
            (
                "scalar_subquery",
                "SELECT (SELECT elements_chain_elements FROM events ORDER BY event DESC LIMIT 1)[1]",
                [("",)],
            ),
            (
                "scalar_subquery_union",
                "SELECT (SELECT elements_chain_elements FROM events WHERE event = '$pageview' UNION ALL SELECT [] WHERE 0)[1]",
                [("",)],
            ),
            (
                "scalar_cte_chained_expr",
                "WITH (SELECT arrayDistinct(elements_chain_elements) FROM events ORDER BY event DESC LIMIT 1) AS a, arrayReverse(a) AS b SELECT b[1]",
                [("",)],
            ),
            (
                "aggregates",
                "SELECT any(elements_chain_elements)[1], argMax(elements_chain_elements, timestamp)[1] FROM events GROUP BY event",
                [("button", "button"), ("", "")],
            ),
            (
                "subquery_column_aliases",
                "SELECT a[1], b[1] FROM (SELECT arrayDistinct(elements_chain_elements) AS a, a FROM events) AS sub(a, b)",
                [("button", "button"), ("", "")],
            ),
            (
                "subquery_column_aliases_swapped_enum",
                "SELECT elements_chain_texts[1] FROM (SELECT elements_chain_elements AS y, elements_chain_texts FROM events) AS sub(elements_chain_texts, z)",
                [("button",), ("",)],
            ),
        ]
    )
    def test_enum_array_unwrapping_across_aliases_ctes_subqueries_and_aggregates(
        self, name: str, query: str, expected: list[tuple[str, ...]]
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
        results = (
            [row[1:] for row in response.results]
            if name in {"same_select_alias", "same_select_where"}
            else response.results
        )
        self.assertCountEqual(results, expected)

    @parameterized.expand(
        [
            ("full_array_filter", "SELECT count() FROM events WHERE has(elements_chain_elements, 'button')"),
            ("plain_string_array", "SELECT elements_chain_texts[1] FROM events"),
            ("array_join_item", "SELECT tag FROM events ARRAY JOIN elements_chain_elements AS tag"),
            (
                "array_join_shadows_outer_cte",
                """
                WITH (SELECT arrayDistinct(elements_chain_elements) FROM events LIMIT 1) AS x
                SELECT tag FROM (SELECT x[1] AS tag FROM events ARRAY JOIN [[1, 2]] AS x)
                """,
            ),
            (
                "subquery_column_aliases_swapped_non_enum",
                "SELECT elements_chain_elements[1] FROM (SELECT [1, 2] AS y, elements_chain_elements FROM events) AS sub(elements_chain_elements, z)",
            ),
            (
                "already_converted_via_array_map",
                "SELECT arrayMap(x -> toString(x), elements_chain_elements)[1] FROM events",
            ),
            (
                "mixed_enum_and_string_union",
                "SELECT x[1] FROM (SELECT elements_chain_elements AS x FROM events UNION ALL SELECT elements_chain_texts AS x FROM events)",
            ),
        ]
    )
    def test_non_enum_and_full_array_reads_are_not_wrapped(self, _name: str, query: str) -> None:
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
        assert "arrayMap(enum_item -> toString(enum_item)," not in response.clickhouse

    def test_scalar_subquery_stays_nullable_under_type_aware_simplification(self) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
            enable_type_aware_cast_simplification=True,
        )
        sql, _ = prepare_and_print_ast(
            parse_select("SELECT coalesce((SELECT event FROM events WHERE 0), 'fallback')"),
            context=context,
            dialect="clickhouse",
        )
        assert "coalesce(" in sql
        response = execute_hogql_query(
            "SELECT coalesce((SELECT event FROM events WHERE 0), 'fallback')",
            team=self.team,
        )
        self.assertEqual(response.results, [("fallback",)])
