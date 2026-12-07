from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import HogQLQueryModifiers

from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.parser import parse_select
from posthog.hogql.printer.utils import prepare_ast_for_printing, print_prepared_ast
from posthog.hogql.property_metadata import PropertyMetadata
from posthog.hogql.transforms.property_types import PropertySwapper

from posthog.property_columns import TableColumn

from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails

BOT = "NOT isLikelyBot(properties.$raw_user_agent)"
# `$host` and the person property have an index that no query below can use. `plain` has no index.
UNREAD = ["minmax_mat_$host", "minmax_mat_pp_email"]


def _column(
    name: str, property_name: str, table_column: TableColumn = "properties", indexed: bool = True
) -> tuple[tuple[str, TableColumn], MaterializedColumn]:
    details = MaterializedColumnDetails(table_column=table_column, property_name=property_name, is_disabled=False)
    return (property_name, table_column), MaterializedColumn(
        name=name, details=details, is_nullable=False, has_minmax_index=indexed
    )


COLUMNS = dict(
    [
        _column("mat_$raw_user_agent", "$raw_user_agent"),
        _column("mat_$host", "$host"),
        _column("mat_$pathname", "$pathname"),
        _column("mat_plain", "plain", indexed=False),
        _column("mat_pp_email", "email", table_column="person_properties"),
    ]
)


class TestIgnoreUnreadColumnSkipIndexes(SimpleTestCase):
    def _ignored(self, query: str, *, enabled: bool | None = True, native: bool = False) -> list[str] | None:
        context = HogQLContext(
            enable_select_queries=True,
            use_new_events_schema=native,
            property_metadata=PropertyMetadata(materialized_columns=lambda: {"events": COLUMNS}),
            database=Database(),
            apply_events_retention_floor=False,
            modifiers=HogQLQueryModifiers(ignoreUnreadColumnSkipIndexes=enabled),
        )
        context.property_swapper = PropertySwapper("UTC", {}, {}, {}, context, False)
        settings = HogQLGlobalSettings()
        prepared = prepare_ast_for_printing(parse_select(query), context, "clickhouse", settings=settings)
        assert prepared is not None
        # Set after preparation, which loads a project's property restrictions from Postgres when it has a team.
        context.team_id = 1
        sql = print_prepared_ast(prepared, context, "clickhouse", settings=settings)
        if settings.ignore_data_skipping_indices is not None:
            assert "ignore_data_skipping_indices='minmax_mat_$" in sql
        else:
            assert "ignore_data_skipping_indices" not in sql
        return settings.ignore_data_skipping_indices

    @parameterized.expand(
        [
            ("filter_in_where", f"SELECT count() FROM events WHERE {BOT}", [*UNREAD, "minmax_mat_$pathname"]),
            ("filter_in_prewhere", f"SELECT count() FROM events PREWHERE {BOT}", [*UNREAD, "minmax_mat_$pathname"]),
            (
                "filter_in_a_subquery",
                f"SELECT count() FROM (SELECT event FROM events WHERE {BOT})",
                [*UNREAD, "minmax_mat_$pathname"],
            ),
            (
                "column_the_filter_reads_keeps_its_index",
                f"SELECT count() FROM events WHERE properties.$pathname = '/' AND {BOT}",
                UNREAD,
            ),
            (
                "column_the_select_reads_keeps_its_index",
                f"SELECT properties.$pathname FROM events WHERE {BOT}",
                UNREAD,
            ),
            (
                "column_another_select_reads_keeps_its_index",
                "SELECT count() FROM events WHERE distinct_id IN "
                f"(SELECT distinct_id FROM events WHERE properties.$pathname = '/') AND {BOT}",
                UNREAD,
            ),
        ]
    )
    def test_ignores_indexes_of_columns_the_query_never_reads(self, _name: str, query: str, expected: list[str]):
        assert self._ignored(query) == sorted(expected)

    @parameterized.expand(
        [
            ("modifier_unset", f"SELECT count() FROM events WHERE {BOT}", None, False),
            ("no_classification", "SELECT count() FROM events WHERE event = 'a'", True, False),
            ("classification_only_in_select", f"SELECT {BOT} FROM events WHERE event = 'a'", True, False),
            ("native_table", f"SELECT count() FROM events WHERE {BOT}", True, True),
        ]
    )
    def test_leaves_the_setting_unset(self, _name: str, query: str, enabled: bool | None, native: bool):
        assert self._ignored(query, enabled=enabled, native=native) is None
