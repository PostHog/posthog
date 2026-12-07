from dataclasses import replace

from posthog.test.base import APIBaseTest, ClickhouseTestMixin, cleanup_materialized_columns

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import HogQLQueryModifiers

from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.parser import parse_select
from posthog.hogql.printer.utils import prepare_ast_for_printing, print_prepared_ast
from posthog.hogql.property_metadata import PropertyMetadata
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.transforms.property_types import PropertySwapper

from posthog.clickhouse.client.execute import sync_execute
from posthog.property_columns import TableColumn

from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails, materialize

BOT = "NOT isLikelyBot(properties.$raw_user_agent)"
# `$host` and the person property have an index that no query below can use. `plain` has no index, and ClickHouse
# cannot read the name of `mat_odd-name` without quotes.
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
        _column("mat_odd-name", "odd-name"),
        _column("mat_pp_email", "email", table_column="person_properties"),
    ]
)


class TestIgnoreUnreadColumnSkipIndexes(SimpleTestCase):
    def _context(self, *, enabled: bool | None = True, native: bool = False) -> HogQLContext:
        context = HogQLContext(
            enable_select_queries=True,
            use_new_events_schema=native,
            property_metadata=PropertyMetadata(materialized_columns=lambda: {"events": COLUMNS}),
            database=Database(),
            apply_events_retention_floor=False,
            modifiers=HogQLQueryModifiers(ignoreUnreadColumnSkipIndexes=enabled),
        )
        context.property_swapper = PropertySwapper("UTC", {}, {}, {}, context, False)
        return context

    def _ignored(
        self,
        query: str,
        *,
        enabled: bool | None = True,
        native: bool = False,
        context: HogQLContext | None = None,
    ) -> str | None:
        context = context or self._context(enabled=enabled, native=native)
        context.team_id = None
        settings = HogQLGlobalSettings()
        prepared = prepare_ast_for_printing(parse_select(query), context, "clickhouse", settings=settings)
        assert prepared is not None
        # Set after preparation, which loads a project's property restrictions from Postgres when it has a team.
        context.team_id = 1
        sql = print_prepared_ast(prepared, context, "clickhouse", settings=settings)
        # The API returns this SQL, and the names in the setting belong to every project.
        assert "ignore_data_skipping_indices" not in sql and "minmax_" not in sql
        return context.execution_only_settings.get("ignore_data_skipping_indices")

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
            (
                "classification_only_in_the_select_of_a_filter_subquery",
                f"SELECT count() FROM events WHERE distinct_id IN (SELECT if({BOT}, distinct_id, '') FROM events)",
                None,
            ),
        ]
    )
    def test_ignores_indexes_of_columns_the_query_never_reads(
        self, _name: str, query: str, expected: list[str] | None
    ) -> None:
        assert self._ignored(query) == (expected and ", ".join(sorted(expected)))

    @parameterized.expand(
        [
            ("modifier_unset", f"SELECT count() FROM events WHERE {BOT}", None, False),
            ("no_classification", "SELECT count() FROM events WHERE event = 'a'", True, False),
            ("classification_only_in_select", f"SELECT {BOT} FROM events WHERE event = 'a'", True, False),
            ("native_table", f"SELECT count() FROM events WHERE {BOT}", True, True),
            ("no_events_read", "SELECT 1 WHERE multiMatchAnyIndex('a', ['a']) > 0", True, False),
        ]
    )
    def test_leaves_the_setting_unset(self, _name: str, query: str, enabled: bool | None, native: bool) -> None:
        assert self._ignored(query, enabled=enabled, native=native) is None

    def test_setting_of_one_query_does_not_reach_another(self) -> None:
        context = self._context()
        copy = replace(context)

        assert self._ignored(f"SELECT count() FROM events WHERE {BOT}", context=copy) is not None
        assert context.execution_only_settings == {}
        assert self._ignored("SELECT count() FROM events WHERE properties.$host = 'a'", context=copy) is None


class TestIgnoreUnreadColumnSkipIndexesExecution(ClickhouseTestMixin, APIBaseTest):
    def test_setting_reaches_clickhouse_and_stays_out_of_the_returned_sql(self) -> None:
        self.addCleanup(cleanup_materialized_columns)
        materialize("events", "unread_property", create_minmax_index=True)

        response = execute_hogql_query(
            f"SELECT count() FROM events WHERE {BOT}",
            self.team,
            # The pass covers the legacy events table only, whichever table the test run reads by default.
            modifiers=HogQLQueryModifiers(ignoreUnreadColumnSkipIndexes=True, useNewEventsSchema=False),
        )

        assert response.results == [(0,)]
        assert response.clickhouse is not None and "unread_property" not in response.clickhouse
        sync_execute("SYSTEM FLUSH LOGS")
        rows = sync_execute(
            "SELECT Settings['ignore_data_skipping_indices'] FROM system.query_log "
            "WHERE JSONExtractInt(log_comment, 'team_id') = %(team_id)s AND type = 'QueryFinish' "
            "AND query LIKE '%%multiMatchAnyIndex%%' ORDER BY event_time DESC LIMIT 1",
            {"team_id": self.team.pk},
        )
        assert rows and "minmax_mat_unread_property" in rows[0][0]
