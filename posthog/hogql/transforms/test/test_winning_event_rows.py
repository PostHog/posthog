import json
from uuid import UUID

from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events

from django.conf import settings
from django.test import SimpleTestCase

from parameterized import param, parameterized

from posthog.schema import HogQLQueryModifiers, PersonsOnEventsMode

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database, _use_person_id_from_person_overrides
from posthog.hogql.parser import parse_select
from posthog.hogql.printer.utils import prepare_ast_for_printing
from posthog.hogql.property_metadata import PropertyMetadata
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.transforms.property_types import PropertySwapper
from posthog.hogql.visitor import TraversingVisitor

LATEST = "SELECT distinct_id, max(timestamp) AS latest, argMax(properties, timestamp) AS document FROM events"


class _Selects(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.selects: list[ast.SelectQuery] = []

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        self.selects.append(node)
        super().visit_select_query(node)

    def visit_field(self, node: ast.Field) -> None:
        pass


class _Subqueries(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.subqueries: list[ast.SelectQuery] = []

    def visit_compare_operation(self, node: ast.CompareOperation) -> None:
        if node.op == ast.CompareOperationOp.GlobalIn and isinstance(node.right, ast.SelectQuery):
            self.subqueries.append(node.right)

    def visit_field(self, node: ast.Field) -> None:
        pass


class TestWinningEventRowsFilter(SimpleTestCase):
    def _filtered(self, query: str, *, native: bool = True, person_overrides: bool = False) -> list[ast.SelectQuery]:
        metadata = PropertyMetadata(event_properties={})
        database = Database()
        if person_overrides:
            _use_person_id_from_person_overrides(database)
        context = HogQLContext(
            use_new_events_schema=native,
            property_metadata=metadata,
            database=database,
            apply_events_retention_floor=False,
        )
        context.property_swapper = PropertySwapper("UTC", metadata.event_properties, {}, {}, context, False)
        prepared = prepare_ast_for_printing(parse_select(query), context, "clickhouse")
        assert prepared is not None
        selects = _Selects()
        selects.visit(prepared)
        return [
            select
            for select in selects.selects
            if select.settings is not None and select.settings.load_balancing == "in_order"
        ]

    def _winners(self, select: ast.SelectQuery) -> ast.SelectQuery:
        subqueries = _Subqueries()
        subqueries.visit(select.where)
        [winners] = subqueries.subqueries
        return winners

    @parameterized.expand(
        [
            param("latest_per_user", f"{LATEST} WHERE event = 'seen' GROUP BY distinct_id", filtered=1),
            param(
                "earliest_per_user",
                "SELECT distinct_id, min(timestamp), argMin(properties, timestamp) FROM events GROUP BY distinct_id",
                filtered=1,
            ),
            param("no_grouping", "SELECT argMax(properties, timestamp) FROM events WHERE event = 'seen'", filtered=1),
            param(
                "document_inside_a_function_and_a_tuple_order_key",
                "SELECT event, argMax(toString(properties), (timestamp, uuid)) FROM events GROUP BY event",
                filtered=1,
            ),
            param(
                "select_inside_a_join",
                "SELECT users.distinct_id, first.document FROM (SELECT distinct_id FROM events GROUP BY distinct_id) AS"
                " users LEFT JOIN (SELECT distinct_id, argMin(properties, timestamp) AS document FROM events GROUP BY"
                " distinct_id) AS first ON first.distinct_id = users.distinct_id",
                filtered=1,
            ),
            param(
                "person_id_over_the_overrides_join",
                "SELECT person_id, argMax(properties, timestamp) FROM events GROUP BY person_id",
                filtered=1,
                person_overrides=True,
            ),
            param(
                "column_beside_the_document",
                "SELECT distinct_id, argMax(event, timestamp), argMax(properties, timestamp) FROM events GROUP BY distinct_id",
                filtered=1,
            ),
            param(
                "property_beside_the_document",
                "SELECT distinct_id, argMax(properties.plan, timestamp), argMax(properties, timestamp) FROM events"
                " GROUP BY distinct_id",
                filtered=0,
            ),
            param(
                "count_reads_every_row",
                "SELECT distinct_id, count(), argMax(properties, timestamp) FROM events GROUP BY distinct_id",
                filtered=0,
            ),
            param(
                "minimum_beside_maximum",
                "SELECT distinct_id, min(timestamp), argMax(properties, timestamp) FROM events GROUP BY distinct_id",
                filtered=0,
            ),
            param(
                "two_order_keys",
                "SELECT distinct_id, max(created_at), argMax(properties, timestamp) FROM events GROUP BY distinct_id",
                filtered=0,
            ),
            param(
                "conditional_aggregate",
                "SELECT distinct_id, argMaxIf(properties, timestamp, event = 'seen') FROM events GROUP BY distinct_id",
                filtered=0,
            ),
            param(
                "one_property_and_no_document",
                "SELECT distinct_id, argMax(properties.plan, timestamp) FROM events GROUP BY distinct_id",
                filtered=0,
            ),
            param(
                "filter_reads_the_document", f"{LATEST} WHERE properties LIKE '%x%' GROUP BY distinct_id", filtered=0
            ),
            param(
                "filter_holds_a_subquery",
                f"{LATEST} WHERE distinct_id IN (SELECT distinct_id FROM events WHERE event = 'paid') GROUP BY distinct_id",
                filtered=0,
            ),
            param("filter_differs_on_each_read", f"{LATEST} WHERE rand() % 2 = 0 GROUP BY distinct_id", filtered=0),
            param(
                "key_read_through_another_join",
                "SELECT person_id, argMax(properties, timestamp) FROM events GROUP BY person_id",
                filtered=0,
            ),
            param("sampled_table", f"{LATEST} SAMPLE 0.1 GROUP BY distinct_id", filtered=0),
            param("legacy_table", f"{LATEST} WHERE event = 'seen' GROUP BY distinct_id", filtered=0, native=False),
        ]
    )
    def test_filters_only_a_select_whose_aggregates_all_follow_one_extreme(
        self, _name: str, query: str, filtered: int, native: bool = True, person_overrides: bool = False
    ) -> None:
        assert len(self._filtered(query, native=native, person_overrides=person_overrides)) == filtered

    @parameterized.expand(
        [
            param(
                "having_and_order_on_the_winning_row",
                "GROUP BY distinct_id HAVING latest > toDateTime('2024-01-01') ORDER BY latest DESC LIMIT 10 OFFSET 20",
                moved=True,
            ),
            param("ordinal_order", "GROUP BY distinct_id ORDER BY 2 DESC LIMIT 10 OFFSET 20", moved=True),
            param("order_by_the_document", "GROUP BY distinct_id ORDER BY document LIMIT 10 OFFSET 20", moved=False),
            param(
                "having_on_the_document",
                "GROUP BY distinct_id HAVING document != '' ORDER BY latest DESC LIMIT 10 OFFSET 20",
                moved=False,
            ),
        ]
    )
    def test_page_moves_into_the_subquery_unless_it_needs_a_document(
        self, _name: str, clauses: str, moved: bool
    ) -> None:
        [select] = self._filtered(f"{LATEST} WHERE event = 'seen' {clauses}")
        winners = self._winners(select)

        assert (winners.limit is not None, winners.offset is not None, bool(winners.order_by)) == (moved, moved, moved)
        assert (select.offset is None) == moved
        # An ordinal would name a column of the subquery, which has other columns than the query.
        assert not any(isinstance(order.expr, ast.Constant) for order in winners.order_by or [])


A, B, C = (UUID(int=number) for number in (1, 2, 3))


class TestWinningEventRowsResults(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        for event, distinct_id, person_id, hour, properties in [
            ("seen", "a", A, 1, {"n": 1, "plan": "free"}),
            ("seen", "b", B, 2, {"n": 2}),
            ("seen", "a", A, 3, {"n": 3}),
            ("seen", "c", C, 4, {"n": 4, "plan": "paid"}),
            ("paid", "a", A, 5, {"n": 5, "plan": "free"}),
        ]:
            _create_event(
                event=event,
                distinct_id=distinct_id,
                person_id=person_id,
                team=self.team,
                timestamp=f"2024-01-02T0{hour}:00:00Z",
                properties=properties,
            )
        flush_persons_and_events()

    @parameterized.expand(
        [
            param(
                "latest_per_user",
                "SELECT distinct_id, argMax(properties, timestamp) FROM events WHERE event = 'seen' GROUP BY distinct_id",
                [("a", 3), ("b", 2), ("c", 4)],
            ),
            param(
                "earliest_per_user",
                "SELECT distinct_id, argMin(properties, timestamp) FROM events WHERE event = 'seen' GROUP BY distinct_id",
                [("a", 1), ("b", 2), ("c", 4)],
            ),
            param(
                "no_grouping",
                "SELECT 'all', argMax(properties, timestamp) FROM events WHERE event = 'seen'",
                [("all", 4)],
            ),
            param(
                "missing_property_as_a_key",
                "SELECT properties.plan, argMax(properties, timestamp) FROM events WHERE event = 'seen' GROUP BY properties.plan",
                [(None, 3), ("free", 1), ("paid", 4)],
            ),
            param(
                "second_page",
                "SELECT distinct_id, argMax(properties, timestamp) FROM events WHERE event = 'seen' GROUP BY distinct_id"
                " ORDER BY max(timestamp) DESC LIMIT 1 OFFSET 1",
                [("a", 3)],
            ),
            param(
                "having_before_the_page",
                "SELECT distinct_id, argMax(properties, timestamp) FROM events WHERE event = 'seen' GROUP BY distinct_id"
                " HAVING max(timestamp) < toDateTime('2024-01-02 04:00:00') ORDER BY max(timestamp) DESC LIMIT 1",
                [("a", 3)],
            ),
            param(
                "ordinal_order",
                "SELECT max(timestamp), distinct_id, argMax(properties, timestamp) FROM events WHERE event = 'seen'"
                " GROUP BY distinct_id ORDER BY 1 LIMIT 1",
                [("b", 2)],
            ),
            param(
                "alias_with_the_name_of_the_order_key",
                "SELECT distinct_id, document FROM (SELECT distinct_id, argMax(properties, timestamp) AS document,"
                " max(timestamp) AS timestamp FROM events WHERE event = 'seen' GROUP BY distinct_id)",
                [("a", 3), ("b", 2), ("c", 4)],
            ),
            param(
                "select_inside_a_join",
                "SELECT buyers.distinct_id, first.document FROM (SELECT distinct_id FROM events WHERE event = 'paid'"
                " GROUP BY distinct_id) AS buyers LEFT JOIN (SELECT distinct_id, argMin(properties, timestamp) AS document"
                " FROM events WHERE event = 'seen' GROUP BY distinct_id) AS first"
                " ON first.distinct_id = buyers.distinct_id",
                [("a", 1)],
            ),
            param(
                "person_id_over_the_overrides_join",
                "SELECT toString(person_id), argMax(properties, timestamp) FROM events WHERE event = 'seen' GROUP BY person_id",
                [(str(A), 3), (str(B), 2), (str(C), 4)],
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
            ),
            param(
                "property_beside_the_document",
                "SELECT argMax(properties.plan, timestamp), argMax(properties, timestamp) FROM events"
                " WHERE event = 'seen' AND distinct_id = 'a'",
                [("free", 3)],
                filtered=False,
            ),
        ]
    )
    def test_returns_the_document_of_the_winning_row(
        self,
        _name: str,
        query: str,
        expected: list[tuple],
        mode: PersonsOnEventsMode | None = None,
        filtered: bool = True,
    ) -> None:
        response = execute_hogql_query(
            parse_select(query), self.team, modifiers=HogQLQueryModifiers(personsOnEventsMode=mode)
        )

        assert response.clickhouse is not None
        on_native_table = settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
        assert ("load_balancing='in_order'" in response.clickhouse) == (filtered and on_native_table)
        rows = [(row[-2], json.loads(row[-1])["n"]) for row in response.results]
        assert sorted(rows, key=str) == sorted(expected, key=str)
