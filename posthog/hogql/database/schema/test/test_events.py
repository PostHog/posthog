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
