from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import HogQLQueryModifiers

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database, _use_person_properties_from_events
from posthog.hogql.database.schema.traffic_type import create_traffic_category_field
from posthog.hogql.parser import parse_select
from posthog.hogql.printer.utils import prepare_ast_for_printing
from posthog.hogql.property_metadata import PropertyMetadata
from posthog.hogql.transforms.property_types import PropertySwapper
from posthog.hogql.visitor import TraversingVisitor

from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails

MARKERS = {"plain", "plain2", "backed", "whole", "other"}
BOT = "NOT isLikelyBot(properties.$raw_user_agent, properties.$ip)"


class _Markers(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.markers: list[str] = []

    def visit_constant(self, node: ast.Constant) -> None:
        if node.value in MARKERS:
            self.markers.append(node.value)

    def visit_call(self, node: ast.Call) -> None:
        if node.name == "multiMatchAnyIndex" and "bot" not in self.markers:
            self.markers.append("bot")
        super().visit_call(node)


def _markers(expr: ast.Expr | None) -> list[str] | None:
    if expr is None:
        return None
    visitor = _Markers()
    visitor.visit(expr)
    return visitor.markers


class TestBotClassificationOutOfPrewhere(SimpleTestCase):
    def _split(
        self,
        where: str,
        *,
        query: str = "SELECT count() FROM events WHERE {where}",
        enabled: bool | None = True,
        native: bool = False,
        person_properties_on_events: bool = False,
    ) -> tuple[list[str] | None, list[str] | None]:
        column = MaterializedColumn(
            name="mat_backed",
            details=MaterializedColumnDetails(table_column="properties", property_name="backed", is_disabled=False),
            is_nullable=False,
        )
        metadata = PropertyMetadata(materialized_columns=lambda: {"events": {("backed", "properties"): column}})
        database = Database()
        if person_properties_on_events:
            _use_person_properties_from_events(database)
        database.get_table("events").fields["$virt_traffic_category"] = create_traffic_category_field(
            name="$virt_traffic_category"
        )
        context = HogQLContext(
            use_new_events_schema=native,
            property_metadata=metadata,
            database=database,
            apply_events_retention_floor=False,
            modifiers=HogQLQueryModifiers(keepBotClassificationOutOfPrewhere=enabled),
        )
        context.property_swapper = PropertySwapper("UTC", {}, {}, {}, context, False)
        prepared = prepare_ast_for_printing(parse_select(query.format(where=where)), context, "clickhouse")
        assert isinstance(prepared, ast.SelectQuery)
        return _markers(prepared.prewhere), _markers(prepared.where)

    @parameterized.expand(
        [
            (
                "other_filters_move_and_the_classification_stays",
                f"event = 'plain' AND {BOT} AND distinct_id = 'plain2'",
                ["plain", "plain2"],
                ["bot"],
            ),
            (
                "cheaper_reads_go_first",
                f"properties.whole = 'whole' AND properties.backed = 'backed' AND {BOT} AND event = 'plain'",
                ["plain", "backed", "whole"],
                ["bot"],
            ),
            (
                "virtual_field",
                "event = 'plain' AND `$virt_traffic_category` IN ('regular')",
                ["plain"],
                ["bot"],
            ),
            (
                "two_classifications_both_stay",
                f"getBotName(properties.$raw_user_agent) = '' AND event = 'plain' AND {BOT}",
                ["plain"],
                ["bot"],
            ),
            (
                "filter_with_a_subquery_stays",
                f"event = 'plain' AND distinct_id IN (SELECT distinct_id FROM events WHERE event = 'other') AND {BOT}",
                ["plain"],
                ["other", "bot"],
            ),
            (
                "filter_that_calls_arrayJoin_stays",
                f"event = 'plain' AND arrayJoin([event]) = 'other' AND {BOT}",
                ["plain"],
                ["other", "bot"],
            ),
            (
                "constant_filter_stays",
                f"event = 'plain' AND 'other' != '' AND {BOT}",
                ["plain"],
                ["other", "bot"],
            ),
        ]
    )
    def test_split(self, _name: str, where: str, prewhere: list[str], kept: list[str]) -> None:
        assert self._split(where) == (prewhere, kept)

    @parameterized.expand(
        [
            ("isLikelyBot", "NOT isLikelyBot(properties.$raw_user_agent)"),
            ("getTrafficType", "getTrafficType(properties.$raw_user_agent, properties.$ip) = 'Regular'"),
            ("getTrafficCategory", "getTrafficCategory(properties.$raw_user_agent) = 'regular'"),
            ("getBotType", "getBotType(properties.$raw_user_agent, properties.$ip) = ''"),
            ("getBotName", "getBotName(properties.$raw_user_agent) = ''"),
            ("getBotOperator", "getBotOperator(properties.$raw_user_agent, properties.$ip) = ''"),
        ]
    )
    def test_every_classification_function_stays_in_where(self, _name: str, classification: str) -> None:
        assert self._split(f"event = 'plain' AND {classification}") == (["plain"], ["bot"])

    def test_split_on_the_native_table(self) -> None:
        split = self._split(f"properties.backed = 'backed' AND {BOT} AND event = 'plain'", native=True)
        assert split == (["plain", "backed"], ["bot"])

    def test_person_property_stored_on_the_event_moves(self) -> None:
        split = self._split(
            f"person.properties.email = 'whole' AND {BOT} AND event = 'plain'", person_properties_on_events=True
        )
        assert split == (["plain", "whole"], ["bot"])

    def test_filter_on_a_joined_table_stays(self) -> None:
        split = self._split(
            f"e.event = 'plain' AND o.event = 'other' AND {BOT.replace('properties', 'e.properties')}",
            query="SELECT count() FROM events e JOIN events o ON e.uuid = o.uuid WHERE {where}",
        )
        assert split == (["plain"], ["other", "bot"])

    @parameterized.expand(
        [
            ("modifier_unset", f"event = 'plain' AND {BOT}", "SELECT count() FROM events WHERE {where}", None),
            (
                "no_classification",
                "event = 'plain' AND distinct_id = 'plain2'",
                "SELECT count() FROM events WHERE {where}",
                True,
            ),
            ("nothing_to_move", BOT, "SELECT count() FROM events WHERE {where}", True),
            (
                "function_that_numbers_rows_in_the_select",
                f"event = 'plain' AND {BOT}",
                "SELECT rowNumberInBlock() FROM events WHERE {where}",
                True,
            ),
            (
                "function_that_numbers_rows_in_the_where",
                f"event = 'plain' AND rowNumberInBlock() < 5 AND {BOT}",
                "SELECT count() FROM events WHERE {where}",
                True,
            ),
            ("final", f"event = 'plain' AND {BOT}", "SELECT count() FROM events FINAL WHERE {where}", True),
            (
                "array_join",
                f"event = 'plain' AND {BOT}",
                "SELECT count() FROM events ARRAY JOIN [event] AS item WHERE {where}",
                True,
            ),
            (
                "events_is_not_the_first_table",
                f"events.event = 'plain' AND {BOT.replace('properties', 'events.properties')}",
                "SELECT count() FROM raw_session_replay_events JOIN events "
                "ON events.distinct_id = raw_session_replay_events.distinct_id WHERE {where}",
                True,
            ),
            (
                "first_table_is_a_subquery",
                "event = 'plain' AND NOT isLikelyBot(ua)",
                "SELECT count() FROM (SELECT event, properties.$raw_user_agent AS ua FROM events) WHERE {where}",
                True,
            ),
        ]
    )
    def test_where_is_left_as_written(self, _name: str, where: str, query: str, enabled: bool | None) -> None:
        prewhere, _ = self._split(where, query=query, enabled=enabled)
        assert prewhere is None

    def test_written_prewhere_is_kept(self) -> None:
        split = self._split(
            f"distinct_id = 'plain2' AND {BOT}",
            query="SELECT count() FROM events PREWHERE event = 'plain' WHERE {where}",
        )
        assert split == (["plain"], ["plain2", "bot"])
