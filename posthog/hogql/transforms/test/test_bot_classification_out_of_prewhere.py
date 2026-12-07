from typing import cast

from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import HogQLQueryModifiers, InCohortVia

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database, _use_person_properties_from_events
from posthog.hogql.database.schema.traffic_type import create_traffic_category_field
from posthog.hogql.database.schema.util.where_clause_extractor import top_level_conjuncts
from posthog.hogql.parser import parse_select
from posthog.hogql.printer.utils import prepare_ast_for_printing
from posthog.hogql.property_metadata import PropertyMetadata
from posthog.hogql.resolver import resolve_types
from posthog.hogql.transforms.bot_classification_out_of_prewhere import keep_bot_classification_out_of_prewhere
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
    def _prepared(
        self,
        where: str,
        *,
        query: str = "SELECT count() FROM events WHERE {where}",
        enabled: bool | None = True,
        native: bool = False,
        person_properties_on_events: bool = False,
        team_id: int | None = 1,
        retention_months: int | None = None,
    ) -> ast.SelectQuery:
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
            team_id=team_id,
            # Set, so that preparation does not load the project's property restrictions from Postgres.
            restricted_properties=set(),
            use_new_events_schema=native,
            property_metadata=metadata,
            database=database,
            apply_events_retention_floor=False,
            modifiers=HogQLQueryModifiers(keepBotClassificationOutOfPrewhere=enabled),
        )
        context.property_swapper = PropertySwapper("UTC", {}, {}, {}, context, False)
        context.events_retention_months = retention_months
        # Preparation loads property definitions from Postgres for a context with a project.
        with patch("posthog.hogql.transforms.property_types.load_property_metadata", return_value=metadata):
            prepared = prepare_ast_for_printing(parse_select(query.format(where=where)), context, "clickhouse")
        assert isinstance(prepared, ast.SelectQuery)
        return prepared

    def _split(
        self,
        where: str,
        *,
        query: str = "SELECT count() FROM events WHERE {where}",
        enabled: bool | None = True,
        native: bool = False,
        person_properties_on_events: bool = False,
        subquery: bool = False,
        team_id: int | None = 1,
    ) -> tuple[list[str] | None, list[str] | None]:
        prepared = self._prepared(
            where,
            query=query,
            enabled=enabled,
            native=native,
            person_properties_on_events=person_properties_on_events,
            team_id=team_id,
        )
        if subquery:
            assert prepared.select_from is not None
            prepared = cast(ast.SelectQuery, prepared.select_from.table)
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
                "whole_properties_column_read_by_hand_goes_last",
                f"JSONExtractString(properties, 'k') = 'whole' AND properties.backed = 'backed' AND {BOT} "
                "AND event = 'plain'",
                ["plain", "backed", "whole"],
                ["bot"],
            ),
            (
                "element_chain_goes_last",
                f"elements_chain = 'whole' AND properties.backed = 'backed' AND {BOT} AND event = 'plain'",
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
                "filter_on_a_lambda_argument_stays",
                f"event = 'plain' AND arrayExists(x -> x = 'other', [event]) AND {BOT}",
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
            (
                "function_that_numbers_rows_behind_a_with_alias",
                f"rn < 5 AND event = 'plain' AND {BOT}",
                "WITH rowNumberInBlock() AS rn SELECT count() FROM events WHERE {where}",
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
                "full_join",
                f"e.event = 'plain' AND {BOT.replace('properties', 'e.properties')}",
                "SELECT count() FROM events e FULL OUTER JOIN events o ON e.uuid = o.uuid WHERE {where}",
                True,
            ),
            (
                "right_join",
                f"e.event = 'plain' AND {BOT.replace('properties', 'e.properties')}",
                "SELECT count() FROM events e RIGHT JOIN events o ON e.uuid = o.uuid WHERE {where}",
                True,
            ),
        ]
    )
    def test_where_is_left_as_written(self, _name: str, where: str, query: str, enabled: bool | None) -> None:
        prewhere, _ = self._split(where, query=query, enabled=enabled)
        assert prewhere is None

    def test_context_without_a_project_is_left_as_written(self) -> None:
        prewhere, _ = self._split(f"event = 'plain' AND {BOT}", team_id=None)
        assert prewhere is None

    def test_project_filter_and_retention_floor_run_first_in_prewhere(self) -> None:
        select = self._prepared(f"event = 'plain' AND {BOT}", team_id=7, retention_months=6)

        assert isinstance(select.prewhere, ast.And)
        project, floor, moved = select.prewhere.exprs
        assert isinstance(project, ast.CompareOperation) and isinstance(project.left, ast.Field)
        assert (project.op, project.left.chain) == (ast.CompareOperationOp.Eq, ["team_id"])
        assert isinstance(project.right, ast.Constant) and project.right.value == 7
        assert isinstance(floor, ast.CompareOperation) and isinstance(floor.left, ast.Field)
        assert (floor.op, floor.left.chain) == (ast.CompareOperationOp.Gt, ["timestamp"])
        assert _markers(moved) == ["plain"]

    def test_read_without_a_retention_limit_gets_no_floor(self) -> None:
        select = self._prepared(f"event = 'plain' AND {BOT}")

        assert isinstance(select.prewhere, ast.And) and len(select.prewhere.exprs) == 2

    def test_filter_on_a_select_alias_stays(self) -> None:
        split = self._split(
            f"label = 'other' AND event = 'plain' AND {BOT}",
            query="SELECT concat(event, '') AS label FROM events WHERE {where}",
        )
        assert split == (["plain"], ["other", "bot"])

    def test_events_read_in_a_subquery_is_split(self) -> None:
        split = self._split(
            f"event = 'plain' AND {BOT}",
            query="SELECT count() FROM (SELECT event FROM events WHERE {where})",
            subquery=True,
        )
        assert split == (["plain"], ["bot"])

    def test_cohort_membership_filter_stays(self) -> None:
        # A later pass replaces the membership test with a read of a joined table when cohorts are joined.
        context = HogQLContext(
            team_id=1,
            database=Database(),
            modifiers=HogQLQueryModifiers(keepBotClassificationOutOfPrewhere=True, inCohortVia=InCohortVia.LEFTJOIN),
        )
        node = resolve_types(
            parse_select(f"SELECT count() FROM events WHERE distinct_id IN COHORT 5 AND event = 'plain' AND {BOT}"),
            context,
            dialect="clickhouse",
        )
        assert isinstance(node, ast.SelectQuery)

        keep_bot_classification_out_of_prewhere(node, context)

        assert _markers(node.prewhere) == ["plain"]
        assert node.where is not None and len(top_level_conjuncts(node.where)) == 2

    def test_written_prewhere_is_kept(self) -> None:
        split = self._split(
            f"distinct_id = 'plain2' AND {BOT}",
            query="SELECT count() FROM events PREWHERE event = 'plain' WHERE {where}",
        )
        assert split == (["plain"], ["plain2", "bot"])
