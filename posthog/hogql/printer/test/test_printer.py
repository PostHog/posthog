import json
import tracemalloc
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Optional, cast
from uuid import UUID

import pytest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    BaseTest,
    ClickhouseTestMixin,
    NewEventsSchemaSnapshotExtension,
    _create_event,
    _create_person,
    clean_varying_query_parts,
    cleanup_materialized_columns,
    flush_persons_and_events,
    get_index_from_explain,
    get_inner_person_subquery_clickhouse_sql,
    materialized,
    snapshot_clickhouse_queries,
)
from unittest import mock
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings

from parameterized import parameterized

from posthog.schema import (
    HogQLQueryModifiers,
    MaterializationMode,
    MaterializedColumnsOptimizationMode,
    PersonsArgMaxVersion,
    PersonsOnEventsMode,
    PropertyGroupsMode,
    SessionTableVersion,
)

from posthog.hogql import ast
from posthog.hogql.constants import (
    MAX_SELECT_POSTHOG_AI_LIMIT,
    MAX_SELECT_RETURNED_ROWS,
    HogQLDialect,
    HogQLGlobalSettings,
    HogQLParserBackend,
    HogQLQuerySettings,
    LimitContext,
)
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import DateDatabaseField, StringDatabaseField
from posthog.hogql.errors import ExposedHogQLError, ImpossibleASTError, QueryError
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.printer import prepare_and_print_ast, prepare_ast_for_printing, print_prepared_ast, to_printed_hogql
from posthog.hogql.printer.clickhouse import (
    PRINTED_SQL_TOO_LARGE_ERROR,
    SUBSTITUTED_SQL_TOO_LARGE_ERROR,
    ClickHousePrinter,
)
from posthog.hogql.property import property_to_expr
from posthog.hogql.property_access_types import RestrictedProperty
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.test.utils import json_dynamic_read_sql, native_stored_document

from posthog.clickhouse.client.escape import substitute_params, substituted_size
from posthog.clickhouse.client.execute import sync_execute
from posthog.clickhouse.events_json import TEMPORARY_PROPERTIES_JSON_TYPE
from posthog.clickhouse.kafka_engine import json_extract_trim_quotes
from posthog.models.event.sql import EVENTS_JSON_DATA_TABLE, EVENTS_PROPERTIES_JSON_TYPE, PERSON_PROPERTIES_JSON_TYPE
from posthog.models.exchange_rate.sql import EXCHANGE_RATE_DICTIONARY_NAME
from posthog.models.instance_setting import override_instance_config
from posthog.models.team.team import WeekStartDay
from posthog.settings.data_stores import CLICKHOUSE_DATABASE

from products.cohorts.backend.models.cohort import Cohort
from products.event_definitions.backend.models import PropertyDefinition
from products.event_definitions.backend.models.property_definition import PropertyType
from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable

from ee.clickhouse.materialized_columns.columns import (
    get_bloom_filter_index_name,
    get_bloom_filter_lower_index_name,
    get_minmax_index_name,
    get_ngram_lower_index_name,
    materialize,
)


def _find_query_plan_node(node: dict, condition: Callable[[dict], bool]) -> dict | None:
    """Return the first query-plan node that meets the condition, searched depth-first."""
    if condition(node):
        return node
    for child in node.get("Plans", []):
        result = _find_query_plan_node(child, condition)
        if result is not None:
            return result
    return None


class TestPrinter(BaseTest):
    maxDiff = None
    snapshot: Any

    # Helper to always translate HogQL with a blank context
    def _expr(
        self,
        query: str,
        context: Optional[HogQLContext] = None,
        dialect: HogQLDialect = "clickhouse",
        settings: Optional[HogQLQuerySettings] = None,
        backend: HogQLParserBackend = "cpp-json",
    ) -> str:
        node = parse_expr(query, backend=backend)
        context = context or HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        select_query = ast.SelectQuery(
            select=[node], select_from=ast.JoinExpr(table=ast.Field(chain=["events"])), settings=settings
        )
        prepared_select_query: ast.SelectQuery = cast(
            ast.SelectQuery,
            prepare_ast_for_printing(select_query, context=context, dialect=dialect, stack=[select_query]),
        )
        return print_prepared_ast(
            prepared_select_query.select[0],
            context=context,
            dialect=dialect,
            stack=[prepared_select_query],
        )

    # Helper to always translate HogQL with a blank context,
    def _select(
        self,
        query: str,
        context: Optional[HogQLContext] = None,
        placeholders: Optional[dict[str, ast.Expr]] = None,
    ) -> str:
        return prepare_and_print_ast(
            parse_select(query, placeholders=placeholders),
            context or HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "clickhouse",
        )[0]

    def _events_table_ref(self) -> str:
        return "events_json AS events" if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else "events"

    def _json_dynamic_subcolumn_expr(self, root: str, property_name: str) -> str:
        # A dotted key is one path name with its dots escaped, not a nested path.
        return self._json_dynamic_subcolumn_path_expr(root, [property_name.replace(".", "%2E")])

    def _json_dynamic_subcolumn_path_expr(self, root: str, property_path: list[str]) -> str:
        text = json_dynamic_read_sql(root, property_path[:1])
        if len(property_path) == 1:
            return text
        return json_extract_trim_quotes(text, *(f"%(hogql_val_{index})s" for index in range(len(property_path) - 1)))

    def _json_dynamic_property_expr(self, property_name: str, table_alias: str = "events") -> str:
        return self._json_dynamic_subcolumn_expr(f"{table_alias}.properties", property_name)

    def _json_dynamic_person_property_expr(self, property_name: str, table_alias: str = "events") -> str:
        return self._json_dynamic_subcolumn_expr(f"{table_alias}.person_properties", property_name)

    def _native_read_settings_suffix(self) -> str:
        # The printer appends this to the global settings of every query that reads the native events table.
        return (
            ", json_type_escape_dots_in_keys=1, output_format_json_escape_forward_slashes=0"
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else ""
        )

    def _with_active_events_table(self, expected_sql: str) -> str:
        if not settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            return expected_sql
        return expected_sql.replace("FROM events", f"FROM {self._events_table_ref()}")

    def _schema_snapshot(self):
        self.snapshot.session.pytest_session.config.option.warn_unused_snapshots = True
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            return self.snapshot(name="new_events_schema", extension_class=NewEventsSchemaSnapshotExtension)
        return self.snapshot

    def _assert_expr_error(
        self,
        expr,
        expected_error,
        dialect: Literal["hogql", "clickhouse"] = "clickhouse",
    ):
        with self.assertRaises(ExposedHogQLError) as context:
            self._expr(expr, None, dialect)
        if expected_error not in str(context.exception):
            raise AssertionError(f"Expected '{expected_error}' in '{str(context.exception)}'")
        self.assertTrue(expected_error in str(context.exception))

    def _assert_select_error(self, statement, expected_error):
        with self.assertRaises(ExposedHogQLError) as context:
            self._select(statement, None)
        if expected_error not in str(context.exception):
            raise AssertionError(f"Expected '{expected_error}' in '{str(context.exception)}'")
        self.assertTrue(expected_error in str(context.exception))

    def _assert_query_error(self, statement, expected_error):
        with self.assertRaises(QueryError) as context:
            self._select(statement, None)
        if expected_error not in str(context.exception):
            raise AssertionError(f"Expected '{expected_error}' in '{str(context.exception)}'")
        self.assertTrue(expected_error in str(context.exception))

    def _pretty(self, query: str):
        printed, _ = prepare_and_print_ast(
            parse_select(query),
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "hogql",
            pretty=True,
        )
        return printed

    def _select_column_names(self, query: str) -> list[str]:
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        prepared = prepare_ast_for_printing(parse_select(query), context=context, dialect="clickhouse")
        assert isinstance(prepared, ast.SelectQuery)
        return ClickHousePrinter(context=context, stack=[prepared]).select_column_names(prepared)

    def _print(
        self,
        query: str,
        context: Optional[HogQLContext] = None,
        placeholders: Optional[dict[str, ast.Expr]] = None,
        settings: Optional[HogQLGlobalSettings] = None,
        dialect: Literal["hogql", "clickhouse"] = "clickhouse",
    ) -> str:
        parsed = parse_select(query, placeholders=placeholders)
        printed, _ = prepare_and_print_ast(
            parsed,
            context or HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            dialect=dialect,
            settings=settings,
        )
        return printed

    @parameterized.expand(
        [
            ("events", 12, "events.timestamp"),
            ("events", 84, "events.timestamp"),
            ("web_stats_dimensional_preaggregated", 12, "web_stats_dimensional_preaggregated.period_bucket"),
            ("web_bounces_dimensional_preaggregated", 12, "web_bounces_dimensional_preaggregated.period_bucket"),
            ("posthog.flag_evaluations", 12, "flag_evaluations.timestamp"),
        ]
    )
    @override_settings(EVENTS_DATA_RETENTION_ENFORCED=True)
    def test_events_retention_floor_applied(self, table: str, months: int, floored_column: str):
        self.team.event_retention_months = months
        context = HogQLContext(team_id=self.team.pk, team=self.team, enable_select_queries=True)
        with patch("products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled", return_value=True):
            sql = self._select(f"select count() from {table}", context=context)
        assert f"toIntervalMonth({months})" in sql
        assert f"greater({floored_column}, minus(now" in sql

    @parameterized.expand([("applied", True), ("deletion_path", False)])
    def test_flag_evaluations_coverage_floor(self, _name: str, apply_events_retention_floor: bool):
        context = HogQLContext(
            team_id=self.team.pk, enable_select_queries=True, apply_events_retention_floor=apply_events_retention_floor
        )
        with (
            time_machine.travel(datetime(2026, 11, 24, 12, tzinfo=UTC), tick=False),
            patch("products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled", return_value=True),
        ):
            sql = self._select("select count() from posthog.flag_evaluations", context=context)
        floor = "greaterOrEquals(flag_evaluations.timestamp, toDateTime64('2026-08-25 00:00:00.000000', 6, 'UTC'))"
        assert (floor in sql) == apply_events_retention_floor

    def test_flag_calls_now_is_fixed_until_the_reads_are_cleared(self):
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        with time_machine.travel(datetime(2026, 11, 24, 23, 59, tzinfo=UTC), tick=False) as traveller:
            first = context.flag_calls_now()
            traveller.shift(timedelta(minutes=2))
            assert context.flag_calls_now() == first
            context.clear_reads()
            assert context.flag_calls_now() > first

    @override_settings(EVENTS_DATA_RETENTION_ENFORCED=False)
    def test_events_retention_floor_not_applied_when_disabled(self):
        self.team.event_retention_months = 12
        context = HogQLContext(team_id=self.team.pk, team=self.team, enable_select_queries=True)
        sql = self._select("select count() from events", context=context)
        assert "toIntervalMonth" not in sql

    @override_settings(EVENTS_DATA_RETENTION_ENFORCED=True)
    def test_events_retention_floor_only_on_events_table(self):
        # The floor is keyed to the events table only — a persons query must not get an events.timestamp floor.
        self.team.event_retention_months = 12
        context = HogQLContext(team_id=self.team.pk, team=self.team, enable_select_queries=True)
        sql = self._select("select count() from persons", context=context)
        assert "greater(events.timestamp, minus(now" not in sql
        assert "toIntervalMonth(12)" not in sql

    @override_settings(EVENTS_DATA_RETENTION_ENFORCED=True)
    def test_events_retention_floor_loads_team_when_not_in_context(self):
        # Prod path: the context carries only team_id (see query.py), so the window is loaded from the DB by id.
        self.team.event_retention_months = 24
        self.team.save()
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        sql = self._select("select count() from events", context=context)
        assert "toIntervalMonth(24)" in sql

    def test_to_printed_hogql(self):
        expr = parse_select("select 1 + 2, 3 from events")
        repsponse = to_printed_hogql(expr, self.team)
        self.assertEqual(
            repsponse, f"SELECT\n    plus(1, 2),\n    3\nFROM\n    events\nLIMIT {MAX_SELECT_RETURNED_ROWS}"
        )

    def test_column_aliases_select_star_subquery_uses_real_column_names(self):
        printed = self._select("select s.* from (select 1 as x, 2 as y, 3 as z) as s (a, b, c)")
        # ClickHouse doesn't support (a, b, c) syntax, so the printer should
        # bake aliases into the inner SELECT
        self.assertNotIn("(a, b, c)", printed)
        self.assertIn("AS a", printed)
        self.assertIn("AS b", printed)
        self.assertIn("AS c", printed)

    def test_column_aliases_explicit_aliased_refs_use_real_names(self):
        printed = self._select("select e.a, e.b from events as e (a, b, c)")
        # e.a should resolve to e.uuid, e.b to e.event in ClickHouse
        self.assertIn("e.uuid", printed)
        self.assertIn("e.event", printed)
        self.assertNotIn("e.a", printed)
        self.assertNotIn("e.b", printed)

    def test_column_aliases_in_where_clause(self):
        printed = self._select("select e.a from events as e (a, b, c) where e.c is not null")
        self.assertIn("e.uuid", printed)
        self.assertIn("e.properties", printed)
        self.assertNotIn("e.a", printed)
        self.assertNotIn("e.c", printed)

    def test_column_aliases_keep_table_filter_column(self):
        printed = self._select("select b from events as e (a, b, c, d, f, g, h, i, j, team_id)")
        self.assertIn("WHERE equals(e.team_id,", printed)
        self.assertNotIn("WHERE equals(e.person_mode,", printed)

    def test_column_aliases_unqualified_refs(self):
        printed = self._select("select a, b from events as e (a, b, c)")
        self.assertIn("e.uuid", printed)
        self.assertIn("e.event", printed)

    def test_column_aliases_remaining_columns_keep_original_names(self):
        # Only 3 aliases for a table with many columns — remaining keep original names
        printed = self._select("select e.a, e.timestamp from events as e (a, b, c)")
        self.assertIn("e.uuid", printed)
        self.assertIn("toTimeZone(e.timestamp", printed)

    def test_column_aliases_original_name_not_accessible(self):
        self._assert_select_error(
            "select e.uuid from events as e (a, b, c)",
            "Field not found: uuid",
        )

    def test_column_aliases_subquery_bakes_into_inner_select(self):
        printed = self._select("select s.a from (select 1 as x, 2 as y) as s (a, b)")
        # For ClickHouse, column aliases are baked into the inner SELECT
        self.assertIn("AS a", printed)
        self.assertIn("AS b", printed)
        self.assertNotIn("(a, b)", printed)

    def test_column_aliases_too_many_error(self):
        self._assert_query_error(
            "select 1 from (select 1 as x) as s (a, b)",
            "1 column(s) but 2 column name(s) were provided",
        )

    @parameterized.expand(
        [
            ("range", "select range from range(10)", "range() is not supported in ClickHouse dialect"),
            (
                "generate_series",
                "select generate_series from generate_series(1, 10)",
                "generate_series() is not supported in ClickHouse dialect",
            ),
        ]
    )
    def test_table_function_not_supported_in_clickhouse(self, _name, query, expected_error):
        self._assert_select_error(query, expected_error)

    def test_lambda_style_clickhouse_prints(self):
        printed = self._select("select lambda x: x + 1")
        self.assertIn("x -> plus(x, 1)", printed)

    def test_array_slice_clickhouse_prints_array_slice(self):
        printed = self._select("select [1, 2, 3][1:3]")
        self.assertIn("arraySlice([1, 2, 3], 1, plus(minus(3, 1), 1))", printed)

    def test_try_cast_non_postgres_error(self):
        self._assert_query_error(
            "select try_cast(1 as Int64)",
            "TRY_CAST is not allowed in clickhouse dialect",
        )

    def test_limit_percent_clickhouse_constant_prints_decimal(self):
        printed = self._select("select 1 from events limit 40 %")
        self.assertIn("LIMIT 0.4", printed)

    def test_limit_percent_clickhouse_expression_error(self):
        self._assert_query_error(
            "select 1 from events limit (60 + 7) %",
            "LIMIT percent with expressions is not supported in clickhouse dialect",
        )

    def test_union_distinct(self):
        expr = parse_select("""select 1 as id union distinct select 2 as id""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            f"SELECT\n    1 AS id\nLIMIT 50000\nUNION DISTINCT\nSELECT\n    2 AS id\nLIMIT {MAX_SELECT_RETURNED_ROWS}",
        )

    def test_intersect(self):
        expr = parse_select("""select 1 as id intersect select 2 as id""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            f"SELECT\n    1 AS id\nLIMIT 50000\nINTERSECT\nSELECT\n    2 AS id\nLIMIT {MAX_SELECT_RETURNED_ROWS}",
        )

    def test_intersect_all_raises_in_clickhouse(self):
        with self.assertRaises(ImpossibleASTError) as context:
            self._select("select 1 as id intersect all select 2 as id")
        self.assertIn("INTERSECT ALL is not supported", str(context.exception))

    def test_intersect_distinct(self):
        expr = parse_select("""select 1 as id intersect distinct select 2 as id""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            f"SELECT\n    1 AS id\nLIMIT 50000\nINTERSECT DISTINCT\nSELECT\n    2 AS id\nLIMIT {MAX_SELECT_RETURNED_ROWS}",
        )

    def test_except(self):
        expr = parse_select("""select 1 as id except select 2 as id""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            f"SELECT\n    1 AS id\nLIMIT 50000\nEXCEPT\nSELECT\n    2 AS id\nLIMIT {MAX_SELECT_RETURNED_ROWS}",
        )

    def test_except_all_raises_in_clickhouse(self):
        with self.assertRaises(ImpossibleASTError) as context:
            self._select("select 1 as id except all select 2 as id")
        self.assertIn("EXCEPT ALL is not supported", str(context.exception))

    def test_union_by_name(self):
        expr = parse_select("""select 1 as a, 2 as b union by name select 3 as b, 4 as a""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            (
                "SELECT\n"
                "    1 AS a,\n"
                "    2 AS b\n"
                "LIMIT 50000\n"
                "UNION DISTINCT BY NAME\n"
                "SELECT\n"
                "    3 AS b,\n"
                "    4 AS a\n"
                f"LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    @parameterized.expand(
        [
            ("union all by name", "UNION ALL"),
            ("union by name", "UNION DISTINCT"),
        ]
    )
    def test_union_by_name_lowered_for_clickhouse(self, operator: str, lowered: str):
        response = self._select(f"select 1 as a, 2 as b {operator} select 3 as b, 4 as a")
        self.assertNotIn("BY NAME", response)
        self.assertIn(f" {lowered} ", response)
        self.assertIn("SELECT 4 AS a, 3 AS b", response)

    @parameterized.expand([("intersect by name",), ("except by name",)])
    def test_intersect_except_by_name_rejected_for_clickhouse(self, operator: str):
        # INTERSECT/EXCEPT bind tighter than UNION, so aligning their operand to the first branch
        # rather than the true set partner would silently mispair columns. No engine supports them,
        # so they are refused rather than lowered.
        with self.assertRaises(QueryError) as context:
            self._select(f"select 1 as a, 2 as b {operator} select 3 as b, 4 as a")
        self.assertIn("is not supported", str(context.exception))

    def test_union_by_name_executes_on_clickhouse(self):
        sql = self._select("select 1 as a, 2 as b union all by name select 3 as b, 4 as a")
        # UNION ALL branches come back in whatever order they finish, so sort before comparing:
        # what matters here is that BY NAME lowering paired each value with the right column.
        self.assertEqual(sorted(sync_execute(sql)), [(1, 2), (4, 3)])

    def test_union_by_name_nested_set_operand_reorders_every_leaf(self):
        response = self._select(
            "select 1 as a, 2 as b union all by name (select 30 as b, 40 as a union all select 50 as b, 60 as a)"
        )
        self.assertNotIn("BY NAME", response)
        self.assertIn("SELECT 40 AS a, 30 AS b", response)
        self.assertIn("SELECT 60 AS a, 50 AS b", response)

    @parameterized.expand(
        [
            ("missing_column", "select 1 as a, 2 as b union all by name select 3 as b", "missing: a"),
            (
                "extra_column",
                "select 1 as a union all by name select 3 as a, 4 as b",
                "unexpected: b",
            ),
            (
                "same_arity_renamed_column",
                "select 1 as a, 2 as b union all by name select 3 as a, 4 as c",
                "missing: b",
            ),
            (
                "duplicate_columns",
                "select uuid, uuid from events union all by name select uuid from events",
                "uniquely named columns",
            ),
            (
                "nested_leaf_arity_mismatch",
                "select 1 as a, 2 as b union all by name (select 3 as b, 4 as a union all select 5 as a, 6 as b, 7 as c)",
                "number of columns",
            ),
        ]
    )
    def test_by_name_invalid_column_sets_raise(self, _name: str, query: str, expected_error: str):
        with self.assertRaises(QueryError) as context:
            self._select(query)
        self.assertIn(expected_error, str(context.exception))

    def test_union_by_name_remaps_positional_order_by(self):
        # `order by 2` on the reordered branch must still sort by the column the user meant. ClickHouse
        # binds a trailing ORDER BY to the last operand, so this needs multiple rows to be observable —
        # a string check alone passes even when the ordinal points at the wrong column. The sentinel
        # first-branch row floats freely across the UNION ALL boundary, so assert only the sorted
        # branch: a correct remap sorts by x (8, 9, 10); a broken one sorts by y (10, 9, 8).
        sql = self._select(
            "select 0 as x, 0 as y union all by name select number as y, (10 - number) as x from numbers(3) order by 2"
        )
        sorted_branch = [row for row in sync_execute(sql) if row[0] != 0]
        self.assertEqual(sorted_branch, [(8, 2), (9, 1), (10, 0)])

    def test_union_by_name_kept_for_postgres_dialect(self):
        response, _ = prepare_and_print_ast(
            parse_select("select 1 as a, 2 as b union all by name select 3 as b, 4 as a"),
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "postgres",
        )
        self.assertIn("UNION ALL BY NAME", response)
        self.assertIn("SELECT 3 AS b, 4 AS a", response)

    @parameterized.expand([("intersect by name",), ("except by name",)])
    def test_intersect_except_by_name_rejected_for_postgres_dialect(self, operator: str):
        # DuckDB supports UNION BY NAME natively but rejects INTERSECT/EXCEPT BY NAME, so the postgres
        # printer must refuse them rather than emit SQL DuckDB won't run.
        with self.assertRaises(QueryError) as context:
            prepare_and_print_ast(
                parse_select(f"select 1 as a, 2 as b {operator} select 3 as b, 4 as a"),
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                "postgres",
            )
        self.assertIn("is not supported", str(context.exception))

    @parameterized.expand([("mysql",), ("snowflake",), ("redshift",)])
    def test_by_name_rejected_in_warehouse_dialects(self, dialect: str):
        with self.assertRaises(QueryError) as context:
            prepare_and_print_ast(
                parse_select("select 1 as a union all by name select 2 as a"),
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                cast(HogQLDialect, dialect),
            )
        self.assertIn("UNION ALL BY NAME is not supported", str(context.exception))

    @parameterized.expand([("intersect all",), ("except all",)])
    def test_intersect_except_all_rejected_for_redshift_and_snowflake(self, operator: str):
        # These extend the permit-all Postgres printer, so without a real gate they would ship
        # INTERSECT ALL/EXCEPT ALL verbatim to engines that don't support them.
        for dialect in ("redshift", "snowflake"):
            with self.assertRaises((QueryError, ImpossibleASTError)):
                prepare_and_print_ast(
                    parse_select(f"select 1 as a {operator} select 1 as a"),
                    HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                    cast(HogQLDialect, dialect),
                )

    @parameterized.expand([("intersect all",), ("except all",)])
    def test_intersect_except_all_permitted_for_mysql(self, operator: str):
        # MySQL 8.0.31+ supports the ALL modifier, so it must not be swept up in the Redshift/Snowflake gate.
        printed, _ = prepare_and_print_ast(
            parse_select(f"select 1 as a {operator} select 1 as a"),
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "mysql",
        )
        self.assertIn(operator.upper(), printed)

    # these share the same priority, should stay in order
    def test_except_and_union(self):
        expr = parse_select("""select 1 as id except select 2 as id union all select 3 as id""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            (
                "SELECT\n"
                "    1 AS id\n"
                "LIMIT 50000\n"
                "EXCEPT\n"
                "SELECT\n"
                "    2 AS id\n"
                "LIMIT 50000\n"
                "UNION ALL\n"
                "SELECT\n"
                "    3 AS id\n"
                "LIMIT 50000"
            ),
        )

    def test_union_and_except(self):
        expr = parse_select("""select 1 as id union all select 2 as id except select 3 as id""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            (
                "SELECT\n"
                "    1 AS id\n"
                "LIMIT 50000\n"
                "UNION ALL\n"
                "SELECT\n"
                "    2 AS id\n"
                "LIMIT 50000\n"
                "EXCEPT\n"
                "SELECT\n"
                "    3 AS id\n"
                "LIMIT 50000"
            ),
        )

    def test_intersect3(self):
        expr = parse_select("""select 1 as id intersect select 2 as id intersect select 3 as id""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            "SELECT\n"
            "    1 AS id\n"
            "LIMIT 50000\n"
            "INTERSECT\n"
            "SELECT\n"
            "    2 AS id\n"
            "LIMIT 50000\n"
            "INTERSECT\n"
            "SELECT\n"
            "    3 AS id\n"
            "LIMIT 50000",
        )

    def test_union3(self):
        expr = parse_select("""select 1 as id union all select 2 as id union all select 3 as id""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            "SELECT\n"
            "    1 AS id\n"
            "LIMIT 50000\n"
            "UNION ALL\n"
            "SELECT\n"
            "    2 AS id\n"
            "LIMIT 50000\n"
            "UNION ALL\n"
            "SELECT\n"
            "    3 AS id\n"
            "LIMIT 50000",
        )

    def test_ignore_nulls_prints(self):
        self.assertEqual(
            self._select("SELECT event IGNORE NULLS FROM events"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000"
            ),
        )

    def test_select_set_order_by_prints(self):
        self.assertEqual(
            self._select("select 1 union all select 2 order by 1"),
            "SELECT 1 LIMIT 50000 UNION ALL SELECT 2 ORDER BY 1 ASC LIMIT 50000",
        )

    def test_intersect_and_union_parens(self):
        expr = parse_select("""select 1 as id intersect (select 2 as id union all select 3 as id)""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            "SELECT\n    1 AS id\nLIMIT 50000\nINTERSECT\n(SELECT\n    2 AS id\nUNION ALL\nSELECT\n    3 AS id)",
        )

    # INTERSECT has higher priority than union
    def test_intersect_and_union(self):
        expr = parse_select("""select 1 as id union all select 2 as id intersect select 3 as id""")
        response = to_printed_hogql(expr, self.team)
        self.assertEqual(
            response,
            (
                "SELECT\n"
                "    1 AS id\n"
                "LIMIT 50000\n"
                "UNION ALL\n"
                "SELECT\n"
                "    2 AS id\n"
                "LIMIT 50000\n"
                "INTERSECT\n"
                "SELECT\n"
                "    3 AS id\n"
                "LIMIT 50000"
            ),
        )

    def test_print_to_string(self):
        assert str(parse_select("select 1 + 2, 3 from events")) == "sql(SELECT plus(1, 2), 3 FROM events)"
        assert str(parse_expr("1 + 2")) == "sql(plus(1, 2))"
        assert str(parse_expr("unknown_field")) == "sql(unknown_field)"

    def test_literals(self):
        self.assertEqual(self._expr("1 + 2"), "plus(1, 2)")
        self.assertEqual(self._expr("-1 + 2"), "plus(-1, 2)")
        self.assertEqual(self._expr("-1 - 2 / (3 + 4)"), "minus(-1, divide(2, plus(3, 4)))")
        self.assertEqual(self._expr("1.0 * 2.66"), "multiply(1.0, 2.66)")
        self.assertEqual(self._expr("1.0 % 2.66"), "modulo(1.0, 2.66)")
        self.assertEqual(self._expr("'string'"), "%(hogql_val_0)s")

    def test_case_insensitive_function_name(self):
        # rand is registered case-insensitively, so uppercase RAND() resolves to rand()
        self.assertEqual(self._expr("rand()"), "rand()")
        self.assertEqual(self._expr("RAND()"), "rand()")

    def test_arrays(self):
        self.assertEqual(self._expr("[]"), "[]")
        self.assertEqual(self._expr("[1,2]"), "[1, 2]")

    def test_array_access(self):
        self.assertEqual(self._expr("[1,2,3][1]"), "[1, 2, 3][1]")
        expected_properties_index = (
            self._json_dynamic_property_expr("1")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')"
        )
        self.assertEqual(
            self._expr("events.properties[1]"),
            expected_properties_index,
        )
        self.assertEqual(self._expr("events.event[1 + 2]"), "events.event[plus(1, 2)]")

        self.assertEqual(self._expr("[1,2,3]?.[1]", dialect="hogql"), "[1, 2, 3]?.[1]")
        self.assertEqual(self._expr("[1,2,3]?.[1]", dialect="clickhouse"), "[1, 2, 3][1]")  # no nullish

    def test_tuples(self):
        self.assertEqual(self._expr("(1,2)"), "tuple(1, 2)")
        self.assertEqual(self._expr("(1,2,[])"), "tuple(1, 2, [])")

    def test_tuple_access(self):
        self.assertEqual(self._expr("(1,2)?.2", dialect="hogql"), "tuple(1, 2)?.2")
        self.assertEqual(self._expr("(1,2)?.2", dialect="clickhouse"), "tuple(1, 2).2")  # no nullish

    def test_lambdas(self):
        self.assertEqual(
            self._expr("arrayMap(x -> x*2, [1,2,3])"),
            "arrayMap(x -> multiply(x, 2), [1, 2, 3])",
        )
        self.assertEqual(
            self._expr("arrayMap((x, y) -> x*y, [1,2,3])"),
            "arrayMap((x, y) -> multiply(x, y), [1, 2, 3])",
        )

    def test_equals_null(self):
        self.assertEqual(self._expr("event == null"), "isNull(events.event)")
        self.assertEqual(self._expr("event != null"), "isNotNull(events.event)")
        self.assertEqual(self._expr("1 == null"), "0")
        self.assertEqual(self._expr("1 != null"), "1")
        printed = self._select(
            "SELECT 1 FROM events AS a LEFT JOIN (SELECT event, distinct_id, uuid FROM events) AS b "
            "ON a.event = b.event AND b.distinct_id IS NULL AND b.uuid IS NOT NULL"
        )
        self.assertIn("ON and(equals(a.event, b.event), isNull(b.distinct_id), isNotNull(b.uuid))", printed)

    def test_fields_and_properties(self):
        self.assertEqual(
            self._expr("properties.bla"),
            (
                self._json_dynamic_property_expr("bla")
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')"
            ),
        )
        self.assertEqual(
            self._expr("properties['bla']"),
            (
                self._json_dynamic_property_expr("bla")
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')"
            ),
        )
        self.assertEqual(
            self._expr("properties['bla']['bla']"),
            (
                self._json_dynamic_subcolumn_path_expr("events.properties", ["bla", "bla"])
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s, %(hogql_val_1)s), ''), 'null'), '^\"|\"$', '')"
            ),
        )
        context = HogQLContext(team_id=self.team.pk)
        self.assertEqual(
            self._expr("properties.$bla", context),
            (
                self._json_dynamic_property_expr("$bla")
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')"
            ),
        )

        with override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=False):
            context = HogQLContext(
                team_id=self.team.pk,
                within_non_hogql_query=True,
                modifiers=HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.DISABLED),
            )
            self.assertEqual(
                self._expr("person.properties.bla", context),
                "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(person_props, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')",
            )
            context = HogQLContext(team_id=self.team.pk)
            self.assertEqual(
                self._expr("person.properties.bla", context),
                "events__person.properties___bla",
            )

        with override_settings(PERSON_ON_EVENTS_OVERRIDE=True):
            context = HogQLContext(
                team_id=self.team.pk,
                within_non_hogql_query=True,
                modifiers=HogQLQueryModifiers(
                    personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS
                ),
            )
            self.assertEqual(
                self._expr("person.properties.bla", context),
                (
                    self._json_dynamic_subcolumn_expr("person_properties", "bla")
                    if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                    else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(person_properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')"
                ),
            )
            context = HogQLContext(team_id=self.team.pk)
            self.assertEqual(
                self._expr("person.properties.bla", context),
                (
                    self._json_dynamic_person_property_expr("bla")
                    if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                    else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.person_properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')"
                ),
            )

    @parameterized.expand([(True,), (False,)])
    def test_type_aware_simplification_modifier_drives_prepare_pipeline(self, modifier_enabled: bool):
        # The production rollout path: the typeAwareCastSimplification modifier (not the internal
        # context flag) must reach the simplifier inside prepare_ast_for_printing.
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(typeAwareCastSimplification=modifier_enabled),
        )
        sql = self._select("SELECT assumeNotNull(1) AS a, toString('x') AS b FROM events", context)

        if modifier_enabled:
            assert "assumeNotNull(" not in sql
            assert "toString(" not in sql
        else:
            assert "assumeNotNull(" in sql
            assert "toString(" in sql

    def test_type_aware_simplification_stays_off_via_production_default_modifiers(self):
        # Tripwire for the default flip: this exercises the real default path
        # (create_default_modifiers_for_team), so turning the simplifier on by default is forced to
        # be a deliberate, reviewed change that updates this test.
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            modifiers=create_default_modifiers_for_team(self.team),
        )
        sql = self._select("SELECT assumeNotNull(1) AS a, toString('x') AS b FROM events", context)

        assert "assumeNotNull(" in sql
        assert "toString(" in sql

    def test_hogql_properties(self):
        self.assertEqual(
            self._expr("event", HogQLContext(team_id=self.team.pk), "hogql"),
            "event",
        )
        self.assertEqual(
            self._expr("person", HogQLContext(team_id=self.team.pk), "hogql"),
            "person",
        )
        self.assertEqual(
            self._expr(
                "person.properties.$browser",
                HogQLContext(team_id=self.team.pk),
                "hogql",
            ),
            "person.properties.$browser",
        )
        self.assertEqual(
            self._expr("properties.$browser", HogQLContext(team_id=self.team.pk), "hogql"),
            "properties.$browser",
        )
        self.assertEqual(
            self._expr(
                "properties.`$browser with a space`",
                HogQLContext(team_id=self.team.pk),
                "hogql",
            ),
            "properties.`$browser with a space`",
        )
        self.assertEqual(
            self._expr(
                'properties."$browser with a space"',
                HogQLContext(team_id=self.team.pk),
                "hogql",
            ),
            "properties.`$browser with a space`",
        )
        self.assertEqual(
            self._expr(
                "properties['$browser with a space']",
                HogQLContext(team_id=self.team.pk),
                "hogql",
            ),
            "properties.`$browser with a space`",
        )
        self.assertEqual(
            self._expr(
                "properties['$browser with a ` tick']",
                HogQLContext(team_id=self.team.pk),
                "hogql",
            ),
            "properties.`$browser with a `` tick`",
        )
        self.assertEqual(
            self._expr(
                "properties['$browser \\\\with a \\n` tick']",
                HogQLContext(team_id=self.team.pk),
                "hogql",
            ),
            "properties.`$browser \\\\with a \\n`` tick`",
        )
        # "dot NUMBER" means "tuple access" in clickhouse. To access strings properties, wrap them in `backquotes`
        self.assertEqual(
            self._expr("properties.1", HogQLContext(team_id=self.team.pk), "hogql"),
            "properties.1",
        )
        self.assertEqual(
            self._expr("properties.`1`", HogQLContext(team_id=self.team.pk), "hogql"),
            "properties.`1`",
        )
        self._assert_expr_error(
            "properties.'no strings'",
            "mismatched input",
            "hogql",
        )

    def test_hogql_properties_json(self):
        context = HogQLContext(team_id=self.team.pk)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            expected_sql = self._json_dynamic_subcolumn_path_expr("events.properties", ["nomat", "json", "yet"])
            expected_values = {"hogql_val_0": "json", "hogql_val_1": "yet"}
        else:
            expected_sql = "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s, %(hogql_val_1)s, %(hogql_val_2)s), ''), 'null'), '^\"|\"$', '')"
            expected_values = {"hogql_val_0": "nomat", "hogql_val_1": "json", "hogql_val_2": "yet"}
        self.assertEqual(
            self._expr("properties.nomat.json.yet", context),
            expected_sql,
        )
        self.assertEqual(context.values, expected_values)

    def test_hogql_properties_use_active_storage_schema(self):
        context = HogQLContext(team_id=self.team.pk)
        expected_browser_sql = (
            self._json_dynamic_property_expr("$browser")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')"
        )
        self.assertEqual(
            self._expr("properties.$browser", context),
            expected_browser_sql,
        )
        self.assertEqual(
            context.values, {} if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else {"hogql_val_0": "$browser"}
        )

        context = HogQLContext(team_id=self.team.pk)
        expected_ai_trace_sql = (
            self._json_dynamic_property_expr("$ai_trace_id")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')"
        )
        self.assertEqual(
            self._expr("properties.$ai_trace_id", context),
            expected_ai_trace_sql,
        )
        self.assertEqual(
            context.values, {} if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else {"hogql_val_0": "$ai_trace_id"}
        )

        context = HogQLContext(team_id=self.team.pk)
        expected_client_id_sql = (
            self._json_dynamic_property_expr("Account.client_id")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')"
        )
        self.assertEqual(
            self._expr("properties.`Account.client_id`", context),
            expected_client_id_sql,
        )
        self.assertEqual(
            context.values,
            {} if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else {"hogql_val_0": "Account.client_id"},
        )

        context = HogQLContext(team_id=self.team.pk)
        expected_dynamic_sql = (
            self._json_dynamic_property_expr("unknown_dynamic_path")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')"
        )
        self.assertEqual(
            self._expr("properties.unknown_dynamic_path", context),
            expected_dynamic_sql,
        )
        self.assertEqual(
            context.values,
            {} if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else {"hogql_val_0": "unknown_dynamic_path"},
        )

    def test_hogql_property_comparisons_use_active_storage_schema(self):
        context = HogQLContext(team_id=self.team.pk)
        expected_sql = (
            "equals(events.properties.`$browser`, %(hogql_val_0)s)"
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "ifNull(equals(replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', ''), %(hogql_val_1)s), 0)"
        )
        self.assertEqual(
            self._expr("properties.$browser = 'Chrome'", context),
            expected_sql,
        )
        self.assertEqual(
            context.values,
            (
                {"hogql_val_0": "Chrome"}
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else {"hogql_val_0": "$browser", "hogql_val_1": "Chrome"}
            ),
        )

    def test_hogql_events_table_uses_active_storage_schema(self):
        printed = self._select(
            "SELECT properties.$browser FROM events",
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
        )
        self.assertIn(f"FROM {self._events_table_ref()}", printed)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertNotIn("JSONExtractRaw", printed)

    def test_hogql_properties_materialized_json_access(self):
        try:
            from ee.clickhouse.materialized_columns.analyze import materialize
        except ModuleNotFoundError:
            # EE not available? Assume we're good
            self.assertEqual(1 + 2, 3)
            return

        context = HogQLContext(team_id=self.team.pk)
        materialize("events", "withmat")
        expected_withmat_sql = (
            self._json_dynamic_subcolumn_path_expr("events.properties", ["withmat", "json", "yet"])
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(nullIf(nullIf(events.mat_withmat, ''), 'null'), %(hogql_val_0)s, %(hogql_val_1)s), ''), 'null'), '^\"|\"$', '')"
        )
        self.assertEqual(
            self._expr("properties.withmat.json.yet", context),
            expected_withmat_sql,
        )
        self.assertEqual(context.values, {"hogql_val_0": "json", "hogql_val_1": "yet"})

        context = HogQLContext(team_id=self.team.pk)
        materialize("events", "withmat_nullable", is_nullable=True)
        expected_nullable_withmat_sql = (
            self._json_dynamic_subcolumn_path_expr("events.properties", ["withmat_nullable", "json", "yet"])
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.mat_withmat_nullable, %(hogql_val_0)s, %(hogql_val_1)s), ''), 'null'), '^\"|\"$', '')"
        )
        self.assertEqual(
            self._expr("properties.withmat_nullable.json.yet", context),
            expected_nullable_withmat_sql,
        )
        self.assertEqual(context.values, {"hogql_val_0": "json", "hogql_val_1": "yet"})

    def test_materialized_fields_and_properties(self):
        try:
            from ee.clickhouse.materialized_columns.analyze import materialize
        except ModuleNotFoundError:
            # EE not available? Assume we're good
            self.assertEqual(1 + 2, 3)
            return
        materialize("events", "$browser")
        self.assertEqual(
            self._expr("properties['$browser']"),
            (
                self._json_dynamic_property_expr("$browser")
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "nullIf(nullIf(events.`mat_$browser`, ''), 'null')"
            ),
        )

        materialize("events", "withoutdollar")
        self.assertEqual(
            self._expr("properties['withoutdollar']"),
            (
                self._json_dynamic_property_expr("withoutdollar")
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "nullIf(nullIf(events.mat_withoutdollar, ''), 'null')"
            ),
        )

        materialize("events", "$browser and string")
        self.assertEqual(
            self._expr("properties['$browser and string']"),
            (
                self._json_dynamic_property_expr("$browser and string")
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "nullIf(nullIf(events.`mat_$browser_and_string`, ''), 'null')"
            ),
        )

        materialize("events", "$browser%%%#@!@")
        self.assertEqual(
            self._expr("properties['$browser%%%#@!@']"),
            (
                self._json_dynamic_property_expr("$browser%%%#@!@")
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "nullIf(nullIf(events.`mat_$browser_______`, ''), 'null')"
            ),
        )

        materialize("events", "nullable_property", is_nullable=True)
        self.assertEqual(
            self._expr("properties['nullable_property']"),
            (
                self._json_dynamic_property_expr("nullable_property")
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "events.mat_nullable_property"
            ),
        )

    def test_property_groups(self):
        context = HogQLContext(
            team_id=self.team.pk,
            modifiers=HogQLQueryModifiers(
                materializationMode=MaterializationMode.AUTO,
                propertyGroupsMode=PropertyGroupsMode.ENABLED,
            ),
        )

        self.assertEqual(
            self._expr("properties['foo']", context),
            (
                self._json_dynamic_property_expr("foo")
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "if(has(events.properties_group_custom, %(hogql_val_0)s), events.properties_group_custom[%(hogql_val_1)s], NULL)"
            ),
        )
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertEqual(context.values, {})
        else:
            self.assertEqual(context.values["hogql_val_0"], "foo")

        with materialized("events", "foo"):
            # Legacy materialized columns take precedence over the property group's map column. JSON subcolumns take
            # precedence over both old physical layouts under the new schema.
            self.assertEqual(
                self._expr("properties['foo']", context),
                (
                    self._json_dynamic_property_expr("foo")
                    if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                    else "nullIf(nullIf(events.mat_foo, ''), 'null')"
                ),
            )

    def test_property_groups_person_properties(self):
        context = HogQLContext(
            team_id=self.team.pk,
            modifiers=HogQLQueryModifiers(
                materializationMode=MaterializationMode.AUTO,
                propertyGroupsMode=PropertyGroupsMode.ENABLED,
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS,
            ),
        )

        self.assertEqual(
            self._expr("person.properties['foo']", context),
            (
                self._json_dynamic_person_property_expr("foo")
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "if(has(events.person_properties_map_custom, %(hogql_val_0)s), events.person_properties_map_custom[%(hogql_val_1)s], NULL)"
            ),
        )
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertEqual(context.values, {})
        else:
            self.assertEqual(context.values["hogql_val_0"], "foo")

    def _test_property_group_comparison(
        self,
        input_expression: str,
        expected_optimized_query: str | None,
        expected_context_values: Mapping[str, Any] | None = None,
        expected_skip_indexes_used: set[str] | None = None,
        expected_skip_indexes_not_used: set[str] | None = None,
    ) -> None:
        def build_context(property_groups_mode: PropertyGroupsMode) -> HogQLContext:
            return HogQLContext(
                team_id=self.team.pk,
                modifiers=HogQLQueryModifiers(
                    materializationMode=MaterializationMode.AUTO,
                    propertyGroupsMode=property_groups_mode,
                ),
            )

        context = build_context(PropertyGroupsMode.OPTIMIZED)
        printed_expr = self._expr(input_expression, context)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            for property_groups_mode in (PropertyGroupsMode.DISABLED, PropertyGroupsMode.ENABLED):
                baseline_context = build_context(property_groups_mode)
                baseline_expr = self._expr(input_expression, baseline_context)
                self.assertEqual(printed_expr % context.values, baseline_expr % baseline_context.values)
            self.assertNotIn("properties_group_", printed_expr)
            self.assertNotIn("person_properties_map_", printed_expr)
            return

        if expected_optimized_query is not None:
            self.assertEqual(printed_expr, expected_optimized_query)
        else:
            unoptimized_context = build_context(PropertyGroupsMode.ENABLED)
            unoptimized_expr = self._expr(input_expression, unoptimized_context)
            # XXX: The placeholders used in the printed expression can vary between the direct and optimized variants,
            # so we string format the context values back into the expression template. This isn't necessarily going to
            # yield a valid ClickHouse expression, but it should generally be good enough to ensure the two expressions
            # are the same.
            self.assertEqual(printed_expr % context.values, unoptimized_expr % unoptimized_context.values)

        if expected_context_values is not None:
            self.assertLessEqual(expected_context_values.items(), context.values.items())

        if expected_skip_indexes_used is not None or expected_skip_indexes_not_used is not None:
            indexes = self._skip_indexes_for_expr(printed_expr, context)
            if expected_skip_indexes_used:
                self.assertTrue(expected_skip_indexes_used.issubset(indexes))
            if expected_skip_indexes_not_used:
                self.assertTrue(expected_skip_indexes_not_used.isdisjoint(indexes))

    def _skip_indexes_for_expr(self, printed_expr: str, context: HogQLContext) -> set[str]:
        # The table needs some data to be able get a `EXPLAIN` result that includes index information -- otherwise
        # the query is optimized to read from `NullSource` which doesn't do us much good here...
        for _ in range(10):
            _create_event(team=self.team, distinct_id="distinct_id", event="event")

        # Include HogQLGlobalSettings() so that when we check indexes, we see what skip indexes would be used with realistic settings.
        # E.g. settings like `transform_null_in=1` can make a dramatic difference to the indexes for queries with `in(X, Y)`
        [[raw_explain_result]] = sync_execute(
            f"EXPLAIN indexes = 1, json = 1 SELECT count() FROM events WHERE {printed_expr}",
            context.values,
            settings={
                k: "1" if v is True else "0" if v is False else str(v)
                for k, v in HogQLGlobalSettings().model_dump().items()
                if v is not None
            },
        )
        read_from_merge_tree_step = _find_query_plan_node(
            json.loads(raw_explain_result)[0]["Plan"],
            condition=lambda node: node["Node Type"] == "ReadFromMergeTree",
        )
        assert read_from_merge_tree_step is not None
        return {index["Name"] for index in read_from_merge_tree_step.get("Indexes", []) if index["Type"] == "Skip"}

    def test_property_groups_optimized_basic_equality_comparisons(self) -> None:
        # Comparing against a (non-empty) string value lets us avoid checking if the key exists or not, and lets us use
        # the bloom filter indices on both keys and values to optimize the comparison operation.
        self._test_property_group_comparison(
            "properties.key = 'value' as eq",
            "equals(events.properties_group_custom[%(hogql_val_0)s], %(hogql_val_1)s) AS eq",
            {"hogql_val_0": "key", "hogql_val_1": "value"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf", "properties_group_custom_values_bf"},
        )
        self._test_property_group_comparison(
            "'value' = properties.key as eq",
            "equals(events.properties_group_custom[%(hogql_val_0)s], %(hogql_val_1)s) AS eq",
            {"hogql_val_0": "key", "hogql_val_1": "value"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf", "properties_group_custom_values_bf"},
        )
        self._test_property_group_comparison(
            "equals(properties.key, 'value') as eq",
            "equals(events.properties_group_custom[%(hogql_val_0)s], %(hogql_val_1)s) AS eq",
            {"hogql_val_0": "key", "hogql_val_1": "value"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf", "properties_group_custom_values_bf"},
        )

        # Only the flag_evaluations table reads one flag from its subcolumn. The events table reads the map.
        self._test_property_group_comparison(
            "properties.`$feature/beta` = 'value' as eq",
            "equals(events.properties_group_feature_flags[%(hogql_val_0)s], %(hogql_val_1)s) AS eq",
            {"hogql_val_0": "$feature/beta", "hogql_val_1": "value"},
        )

        # Don't optimize comparisons to types that require non-trivial type conversions.
        self._test_property_group_comparison("properties.key = 1", None)

        # TODO: We'll want to eventually support this type of expression where the right hand side is a non-``Nullable``
        # value, since this would allow expressions that only reference constant values to also use the appropriate
        # index, but for right now we only want to optimize comparisons to constant values directly for simplicity.
        self._test_property_group_comparison("properties.key = lower('value')", None)

        # The opposite case as above: ``Nullable`` values should _not_ be optimized (because we don't know which
        # optimization to apply).
        self._test_property_group_comparison("properties.key = nullIf('a', 'a')", None)

        # ... unless we can distinguish ``Nullable(Nothing)`` from ``Nullable(*)`` -- this _could_ be safely optimized.
        self._test_property_group_comparison("properties.key = lower(NULL)", None)

    def test_property_groups_optimized_boolean_equality_comparisons(self) -> None:
        PropertyDefinition.objects.create(
            team=self.team, name="is_boolean", property_type="Boolean", type=PropertyDefinition.Type.EVENT
        )

        self._test_property_group_comparison(
            "properties.is_boolean = true",
            "equals(events.properties_group_custom[%(hogql_val_0)s], 'true')",
            {"hogql_val_0": "is_boolean"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf", "properties_group_custom_values_bf"},
        )

        self._test_property_group_comparison(
            "properties.is_boolean = false",
            "equals(events.properties_group_custom[%(hogql_val_0)s], 'false')",
            {"hogql_val_0": "is_boolean"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf", "properties_group_custom_values_bf"},
        )

        # Don't try to optimize not equals comparisons: NULL handling here is tricky, and we wouldn't get any benefit
        # from using the indexes anyway.
        self._test_property_group_comparison("properties.is_boolean != true", None, expected_skip_indexes_used=set())
        self._test_property_group_comparison("properties.is_boolean != false", None, expected_skip_indexes_used=set())

    def test_property_groups_optimized_empty_string_equality_comparisons(self) -> None:
        # Keys that don't exist in a map return default values for the type -- in our case empty strings -- so we need
        # to check whether or not the key exists in the map *and* compare the value in the map is the empty string or
        # not. We can still utilize the bloom filter index on keys, but the empty string isn't stored in the bloom
        # filter so it won't be used here.
        self._test_property_group_comparison(
            "properties.key = '' as eq",
            "and(has(events.properties_group_custom, %(hogql_val_0)s), equals(events.properties_group_custom[%(hogql_val_1)s], %(hogql_val_2)s)) AS eq",
            {"hogql_val_0": "key", "hogql_val_1": "key", "hogql_val_2": ""},
            expected_skip_indexes_used={"properties_group_custom_keys_bf"},
        )
        self._test_property_group_comparison(
            "equals(properties.key, '') as eq",
            "and(has(events.properties_group_custom, %(hogql_val_0)s), equals(events.properties_group_custom[%(hogql_val_1)s], %(hogql_val_2)s)) AS eq",
            {"hogql_val_0": "key", "hogql_val_1": "key", "hogql_val_2": ""},
            expected_skip_indexes_used={"properties_group_custom_keys_bf"},
        )

    def test_property_groups_optimized_null_comparisons(self) -> None:
        # NOT NULL comparisons should check to see if the key exists within the map (and should use the bloom filter to
        # optimize the check), but do not need to load the values subcolumn.
        self._test_property_group_comparison(
            "properties.key is not null as p",
            "has(events.properties_group_custom, %(hogql_val_0)s) AS p",
            {"hogql_val_0": "key"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf"},
        )
        self._test_property_group_comparison(
            "properties.key != null as p",
            "has(events.properties_group_custom, %(hogql_val_0)s) AS p",
            {"hogql_val_0": "key"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf"},
        )
        self._test_property_group_comparison(
            "isNotNull(properties.key) as p",
            "has(events.properties_group_custom, %(hogql_val_0)s) AS p",
            {"hogql_val_0": "key"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf"},
        )

        # NULL comparisons don't really benefit from the bloom filter index like NOT NULL comparisons do, but like
        # above, only need to check the keys subcolumn and not the values subcolumn.
        self._test_property_group_comparison(
            "properties.key is null as p",
            "not(has(events.properties_group_custom, %(hogql_val_0)s)) AS p",
            {"hogql_val_0": "key"},
        )
        self._test_property_group_comparison(
            "properties.key = null as p",
            "not(has(events.properties_group_custom, %(hogql_val_0)s)) AS p",
            {"hogql_val_0": "key"},
        )
        self._test_property_group_comparison(
            "isNull(properties.key) as p",
            "not(has(events.properties_group_custom, %(hogql_val_0)s)) AS p",
            {"hogql_val_0": "key"},
        )

    def test_property_groups_optimized_has(self) -> None:
        self._test_property_group_comparison(
            "JSONHas(properties, 'key') as j",
            "has(events.properties_group_custom, %(hogql_val_0)s) AS j",
            {"hogql_val_0": "key"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf"},
        )

        # TODO: Chained operations/path traversal could be optimized further, but is left alone for now.
        self._test_property_group_comparison("JSONHas(properties, 'foo', 'bar')", None)

        with materialized("events", "key"):
            self._test_property_group_comparison(
                "JSONHas(properties, 'key') as j",
                "has(events.properties_group_custom, %(hogql_val_0)s) AS j",
                {"hogql_val_0": "key"},
                expected_skip_indexes_used={"properties_group_custom_keys_bf"},
            )

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_json_has_uses_direct_json_subcolumns(self) -> None:
        for key in ("dynamic_key", "$ai_trace_id", "$browser", "$exception_list", "$feature_flags"):
            context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
            printed = self._expr(f"JSONHas(properties, '{key}')", context)
            rows = sync_execute(
                f"SELECT {printed} FROM (SELECT CAST(arrayJoin(%(documents)s), %(json_type)s) AS properties) AS events",
                {**context.values, "documents": ["{}"], "json_type": EVENTS_PROPERTIES_JSON_TYPE()},
            )
            self.assertEqual(rows, [(0,)])
            self.assertNotIn("JSONExtractKeysAndValuesRaw", printed)

        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        printed = self._expr("JSONHas(properties, 'metadata', 'score')", context)
        self.assertIn("JSONHas(ifNull(", printed)
        self.assertIn("events.properties.metadata", printed)
        self.assertNotIn("JSONExtractKeysAndValuesRaw", printed)

        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        printed = self._expr("JSONHas(properties, 'items', 1)", context)
        self.assertIn("JSONHas(ifNull(", printed)
        self.assertIn("events.properties.items", printed)
        self.assertNotIn("JSONExtractKeysAndValuesRaw", printed)

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_keyed_json_extracts_avoid_blob_reconstruction(self) -> None:
        # Extracting one key must read only that subcolumn — falling back to the reconstructed
        # whole-properties blob is a large per-row serialization cost.
        for expression in (
            "JSONExtract(properties, 'cart_items', 'Array(String)')",
            "JSONExtractRaw(properties, 'custom_key')",
            "JSONExtractRaw(properties, 'items', 1)",
        ):
            printed = self._expr(expression, HogQLContext(team_id=self.team.pk, enable_select_queries=True))
            self.assertNotIn("JSONExtractKeysAndValuesRaw", printed, expression)
            self.assertIn("events.properties.", printed, expression)

    @parameterized.expand(
        [
            (expression, quoted, properties, expected)
            for expression, quoted in [
                ("properties", False),
                ("toJSONString(properties)", True),
                ("JSONExtractString(toJSONString(tuple(properties)), 1)", False),
            ]
            for properties, expected in [
                ({}, {}),
                (
                    {"$exception_types": ["TypeError"], "items": [None, "", {}, []], "custom_empty": []},
                    {"$exception_types": ["TypeError"], "items": [None, "", {}, []], "custom_empty": []},
                ),
                ({"$exception_types": [], "custom_empty": []}, {"$exception_types": [], "custom_empty": []}),
                ({"$browser": "", "note": ""}, {"note": ""}),
            ]
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_to_json_string_strips_empty_values(
        self, expression: str, quoted: bool, properties: dict[str, object], expected: dict[str, object]
    ) -> None:
        printed = self._expr(expression)
        [(serialized,)] = sync_execute(
            f"SELECT {printed} FROM (SELECT CAST(%(raw)s, %(json_type)s) AS properties, "
            "CAST('{}', %(temporary_type)s) AS temporary_properties, CAST([], 'Array(String)') AS properties_null_keys, "
            "CAST([], 'Array(String)') AS temporary_properties_null_keys) AS events",
            {
                "raw": native_stored_document(json.dumps(properties)),
                "json_type": EVENTS_PROPERTIES_JSON_TYPE(),
                "temporary_type": TEMPORARY_PROPERTIES_JSON_TYPE,
            },
        )
        document = json.loads(serialized) if quoted else serialized
        self.assertEqual(json.loads(document), expected)

    @parameterized.expand(
        [
            ("value", "%FREE tier%", {0}, True),
            ("value_after_escaped_newline", "%second%", {1}, True),
            ("value_inside_array", "%A-17%", {3}, True),
            ("temporary_property", "%stack trace%", {3}, True),
            ("dotted_name", "%customer.tier%", {1}, True),
            ("declared_name_only_where_set", "%$browser%", {1}, True),
            ("declared_map_name", "%$feature_flags%", set(), True),
            ("flag_name", "%$feature/new-checkout%", {2}, True),
            ("flag_variant", "%blue%", {2}, True),
            ("flag_sentinel", "%$false%", set(), True),
            ("active_flags_name", "%$active_feature_flags%", {2}, True),
            ("wildcard_inside_name", "%new_checkout%", {2}, True),
            ("wildcard_not_for_escaped_quote", "%free_trial%", set(), True),
            ("wildcard_for_escaping_backslash", "%first_nsecond%", {1}, True),
            ("wildcard_for_quote_inside_array_text", "% _red%", {3}, True),
            ("name_and_value", '%"plan":"free%', {0}, False),
            ("colon_before_number", "%:57%", {0}, False),
            ("brace_after_number", "%57}%", {0}, False),
            ("wildcard_for_quote", "%seats_:57%", {0}, False),
            ("bracket_of_active_flags", "%[%", {2, 3}, False),
            ("escaped_line_separator", "%up\u2028down%", set(), False),
            ("two_texts", "%free%seats%", {0}, False),
            ("anchored", "free tier%", set(), False),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_document_search_matches_rebuilt_document(
        self, _name: str, pattern: str, expected: set[int], searches_members: bool
    ) -> None:
        documents: list[tuple[dict[str, object], dict[str, object]]] = [
            ({"label": 'free"trial', "plan": "free tier", "seats": 57}, {}),
            ({"customer.tier": "pro", "$browser": "Chrome", "note": "first\nsecond"}, {}),
            ({"$feature_flags": {"new-checkout": "$false", "button": "blue"}}, {}),
            (
                {"items": [{"sku": "A-17"}], "tags": '["green", "red"]', "memo": "up\u2028down"},
                {"$exception_list": "stack trace"},
            ),
        ]
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        search = self._expr(f"toString(properties) ILIKE '{pattern}'", context)
        negated = self._expr(f"properties NOT ILIKE '{pattern}'", context)
        rebuilt = self._expr(f"concat(toString(properties), '') ILIKE '{pattern}'", context)
        rows = sync_execute(
            f"SELECT index, {search}, {negated}, {rebuilt} FROM (SELECT document.1 AS index, "
            "CAST(document.2, %(json_type)s) AS properties, CAST(document.3, %(temporary_type)s) AS temporary_properties "
            "FROM (SELECT arrayJoin(%(documents)s) AS document)) AS events",
            {
                **context.values,
                "documents": [
                    (index, native_stored_document(json.dumps(sent)), json.dumps(temporary))
                    for index, (sent, temporary) in enumerate(documents)
                ],
                "json_type": EVENTS_PROPERTIES_JSON_TYPE(),
                "temporary_type": TEMPORARY_PROPERTIES_JSON_TYPE,
            },
            settings={"json_type_escape_dots_in_keys": 1, "output_format_json_escape_forward_slashes": 0},
        )

        self.assertEqual({index for index, found, _, _ in rows if found}, expected)
        self.assertEqual({index for index, _, not_found, _ in rows if not not_found}, expected)
        self.assertEqual({index for index, _, _, found in rows if found}, expected)
        self.assertEqual("JSONExtractKeysAndValuesRaw" not in search, searches_members)

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_person_document_search_skips_unset_declared_names(self) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS
            ),
        )
        searches = [
            self._expr(f"toString(person.properties) LIKE '{pattern}'", context)
            for pattern in ("%$browser%", "%a@example.com%")
        ]
        for search in searches:
            self.assertNotIn("JSONExtractKeysAndValuesRaw", search)
        rows = sync_execute(
            f"SELECT {', '.join(searches)} FROM (SELECT CAST(arrayJoin(%(documents)s), %(json_type)s) AS person_properties) "
            "AS events",
            {
                **context.values,
                "documents": ['{"email": "a@example.com"}', '{"$browser": "Chrome"}'],
                "json_type": PERSON_PROPERTIES_JSON_TYPE(),
            },
        )
        self.assertEqual(rows, [(0, 1), (1, 0)])

    @parameterized.expand(
        [
            ({}, None, 0, 0),
            ({"$groups": {"project": "p"}}, {"project": "p"}, 1, 0),
            ({"$groups": {"organization": "o", "custom": "c"}}, {"organization": "o", "custom": "c"}, 1, 1),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_groups_omit_typed_defaults(
        self,
        properties: dict[str, object],
        expected_groups: dict[str, str] | None,
        has_groups: int,
        has_organization: int,
    ) -> None:
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        printed = self._expr(
            "tuple(properties.$groups, JSONHas(properties, '$groups'), JSONHas(properties, '$groups', 'organization'), properties.$groups IS NULL, properties.$groups.organization)",
            context,
        )
        [(result,)] = sync_execute(
            f"SELECT {printed} FROM (SELECT CAST(%(raw)s, %(json_type)s) AS properties) AS events",
            {
                **context.values,
                "raw": native_stored_document(json.dumps(properties)),
                "json_type": EVENTS_PROPERTIES_JSON_TYPE(),
            },
        )
        self.assertEqual(json.loads(result[0]) if result[0] is not None else None, expected_groups)
        self.assertEqual(result[1:4], (has_groups, has_organization, int(expected_groups is None)))
        self.assertEqual(result[4], (expected_groups or {}).get("organization"))

    @parameterized.expand(
        [
            (None, True),
            ("$feature/flag.with.dot", True),
            ("$feature_flags", True),
            (None, False),
        ]
    )
    def test_feature_flag_json_extracts_match_map_document(self, restricted: str | None, populated: bool) -> None:
        flags = {"flag.with.dot": "control", "numeric": "42", "enabled": "true"} if populated else {}
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=True)
        context.restricted_properties = (
            {RestrictedProperty(name=restricted, property_type=PropertyDefinition.Type.EVENT)} if restricted else set()
        )
        extracts = [
            "JSONExtractString(properties, '$feature_flags', 'flag.with.dot')",
            "JSONExtractString(properties, '$feature_flags', concat('flag.', 'with.dot'))",
            "JSONExtractString(properties, '$feature_flags', 'missing')",
            "JSONExtractRaw(properties, '$feature_flags')",
            "JSONExtractRaw(properties, '$feature_flags', 'flag.with.dot')",
            "JSONExtract(properties, '$feature_flags', 'Map(String, String)')",
            "JSONExtractKeys(properties, '$feature_flags')",
            "JSONExtractKeysAndValues(properties, '$feature_flags', 'String')",
            "JSONExtractKeysAndValuesRaw(properties, '$feature_flags')",
            "JSONExtractArrayRaw(properties, '$feature_flags')",
            "JSONExtractInt(properties, '$feature_flags', 'numeric')",
            "JSONExtractUInt(properties, '$feature_flags', 'numeric')",
            "JSONExtractFloat(properties, '$feature_flags', 'numeric')",
            "JSONExtractBool(properties, '$feature_flags', 'enabled')",
        ]
        expression = "tuple(" + ", ".join(extracts) + ")"
        printed = self._expr(expression, context)
        actual = sync_execute(
            f"SELECT {printed} FROM (SELECT CAST(%(raw)s, %(json_type)s) AS properties) AS events",
            {
                **context.values,
                "raw": json.dumps({"$feature_flags": flags}),
                "json_type": EVENTS_PROPERTIES_JSON_TYPE(),
            },
        )
        visible_flags = {
            key: value for key, value in flags.items() if restricted not in ("$feature_flags", f"$feature/{key}")
        }
        expected = sync_execute(
            f"SELECT {expression} FROM (SELECT %(raw)s AS properties)",
            {"raw": json.dumps({"$feature_flags": visible_flags} if visible_flags else {})},
        )
        self.assertEqual(actual, expected)

    def test_instance_setting_enables_new_events_schema(self) -> None:
        # The production rollout lever is the instance setting, not the env var — a fresh context
        # must pick up a runtime flip.
        with override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA", True):
            sql = self._select("SELECT event FROM events")
            legacy_sql = self._select(
                "SELECT event FROM events",
                HogQLContext(
                    team_id=self.team.pk,
                    enable_select_queries=True,
                    modifiers=HogQLQueryModifiers(useNewEventsSchema=False),
                ),
            )
        self.assertIn("FROM events_json", sql)
        self.assertNotIn("events_json", legacy_sql)

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_instance_setting_team_allowlist_enables_new_events_schema(self) -> None:
        with override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA", False):
            with override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", f" 999999, {self.team.pk} "):
                sql = self._select("SELECT event FROM events")
            self.assertIn("FROM events_json", sql)

            # A list naming only other teams must not flip this team, unless the query's modifier asks for it.
            with override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", "999999"):
                sql = self._select("SELECT event FROM events")
                native_sql = self._select(
                    "SELECT event FROM events",
                    HogQLContext(
                        team_id=self.team.pk,
                        enable_select_queries=True,
                        modifiers=HogQLQueryModifiers(useNewEventsSchema=True),
                    ),
                )
            self.assertNotIn("FROM events_json", sql)
            self.assertIn("FROM events_json", native_sql)

            with override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", "invalid"):
                with pytest.raises(ValueError):
                    self._select("SELECT event FROM events")

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_percent_property_keys_print_as_escaped_paths(self) -> None:
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)

        for expression in ("JSONHas(properties, 'bad%key')", "JSONExtractRaw(properties, 'bad%key')"):
            printed = self._expr(expression, context)
            self.assertIn("events.properties.`bad\\x25key`", printed)
            self.assertNotIn("getSubcolumn", printed)
            self.assertNotIn("JSONExtractKeysAndValuesRaw", printed)

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_dotted_property_keys_stay_flat(self) -> None:
        # `a.b` in backticks is one key, stored under the escaped path name; `properties.a.b` is the nested path.
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        self.assertEqual(
            self._expr("properties.`a.b`", context), self._json_dynamic_subcolumn_expr("events.properties", "a.b")
        )
        self.assertEqual(context.values, {})

        nested_context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        self.assertEqual(
            self._expr("properties.a.b", nested_context),
            self._json_dynamic_subcolumn_path_expr("events.properties", ["a", "b"]),
        )
        self.assertEqual(nested_context.values, {"hogql_val_0": "b"})

        document = native_stored_document(json.dumps({"a.b": "flat", "a": {"b": "nested"}}))
        for expression, expected in (("properties.`a.b`", "flat"), ("properties.a.b", "nested")):
            context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
            printed = self._expr(expression, context)
            [(value,)] = sync_execute(
                f"SELECT {printed} FROM (SELECT CAST(%(raw)s, %(json_type)s) AS properties) AS events",
                {**context.values, "raw": document, "json_type": EVENTS_PROPERTIES_JSON_TYPE()},
                settings={"json_type_escape_dots_in_keys": 1, "type_json_skip_duplicated_paths": 1},
            )
            self.assertEqual(value, expected, expression)

    def test_property_groups_optimized_in_comparisons(self) -> None:
        # The IN operator works much like equality when the right hand side of the expression is all constants. Like
        # equality, it also needs to handle the empty string special case.
        # We check which skip indexes are used on the test DB, but please test this on a prod-sized DB too when changing this.
        self._test_property_group_comparison(
            "properties.key IN ('a', 'b')",
            "and(has(events.properties_group_custom, %(hogql_val_0)s), in(events.properties_group_custom[%(hogql_val_1)s], tuple(%(hogql_val_2)s, %(hogql_val_3)s)))",
            {"hogql_val_0": "key", "hogql_val_1": "key", "hogql_val_2": "a", "hogql_val_3": "b"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf"},
            expected_skip_indexes_not_used={"properties_group_custom_values_bf"},
        )
        self._test_property_group_comparison(
            "properties.key IN ['a', 'b']",
            "and(has(events.properties_group_custom, %(hogql_val_0)s), in(events.properties_group_custom[%(hogql_val_1)s], tuple(%(hogql_val_2)s, %(hogql_val_3)s)))",
            {"hogql_val_0": "key", "hogql_val_1": "key", "hogql_val_2": "a", "hogql_val_3": "b"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf"},
            expected_skip_indexes_not_used={"properties_group_custom_values_bf"},
        )

        # Single string value converts to equality comparison
        self._test_property_group_comparison(
            "properties.key IN 'a'",  # strange, but syntactically valid
            "equals(events.properties_group_custom[%(hogql_val_0)s], %(hogql_val_1)s)",
            {"hogql_val_0": "key", "hogql_val_1": "a"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf", "properties_group_custom_values_bf"},
        )
        self._test_property_group_comparison(
            "properties.key IN ['a']",
            "equals(events.properties_group_custom[%(hogql_val_0)s], %(hogql_val_1)s)",
            {"hogql_val_0": "key", "hogql_val_1": "a"},
            expected_skip_indexes_used={"properties_group_custom_keys_bf", "properties_group_custom_values_bf"},
        )

        # Single empty string does need to check if the key exists as well as equality
        self._test_property_group_comparison(
            "properties.key IN ''",
            "and(has(events.properties_group_custom, %(hogql_val_0)s), equals(events.properties_group_custom[%(hogql_val_1)s], %(hogql_val_2)s))",
            {"hogql_val_0": "key", "hogql_val_1": "key", "hogql_val_2": ""},
            expected_skip_indexes_used={"properties_group_custom_keys_bf"},
            expected_skip_indexes_not_used={"properties_group_custom_values_bf"},
        )

        # Tuples with empty string or NULL - bail out of tuple optimization (use default behavior)
        self._test_property_group_comparison("properties.key IN ('a', 'b', '')", None)
        self._test_property_group_comparison("properties.key IN ('', NULL)", None)
        self._test_property_group_comparison("properties.key IN ('a', 'b', NULL)", None)

        # NULL values are can be equal if using transform_null_in = 1, which we do by default
        # https://clickhouse.com/docs/operations/settings/settings#transform_null_in
        # https://clickhouse.com/docs/en/sql-reference/operators/in#null-processing
        self.assertTrue(
            HogQLGlobalSettings().transform_null_in
        )  # if changing this assumption, you'll need to change the printer too
        self._test_property_group_comparison(
            "properties.key in NULL",
            "in(if(has(events.properties_group_custom, %(hogql_val_0)s), events.properties_group_custom[%(hogql_val_1)s], NULL), NULL)",
        )
        self._test_property_group_comparison(
            "properties.key in (NULL)",
            "in(if(has(events.properties_group_custom, %(hogql_val_0)s), events.properties_group_custom[%(hogql_val_1)s], NULL), NULL)",
        )
        self._test_property_group_comparison(
            "properties.key in (NULL, NULL, NULL)",
            "in(if(has(events.properties_group_custom, %(hogql_val_0)s), events.properties_group_custom[%(hogql_val_1)s], NULL), tuple(NULL, NULL, NULL))",
        )
        self._test_property_group_comparison(
            "properties.key in [NULL, NULL, NULL]",
            "in(if(has(events.properties_group_custom, %(hogql_val_0)s), events.properties_group_custom[%(hogql_val_1)s], NULL), [NULL, NULL, NULL])",
        )
        self._test_property_group_comparison(
            "properties.`$feature/beta` in NULL",
            "in(if(has(events.properties_group_feature_flags, %(hogql_val_0)s), events.properties_group_feature_flags[%(hogql_val_1)s], NULL), NULL)",
        )

        # Don't optimize comparisons to types that require additional type conversions.
        self._test_property_group_comparison("properties.key in true", None)
        self._test_property_group_comparison("properties.key in (true, false)", None)
        self._test_property_group_comparison("properties.key in 1", None)
        self._test_property_group_comparison("properties.key in (1, 2, 3)", None)

        # Only direct constant comparison is supported for now -- see above.
        self._test_property_group_comparison("properties.key in lower('value')", None)
        self._test_property_group_comparison("properties.key in (lower('a'), lower('b'))", None)

    def test_event_property_groups_optimized_in_query_results(self):
        # Unique event name so the query below sees only this test's events. Postgres teams roll back
        # between tests but ClickHouse events don't, so a reused team_id can carry foreign events from
        # another test class into an un-scoped `FROM events` query (a null-valued one polluted the
        # `value IN (NULL)` case in CI).
        event_name = "property_groups_result_test"
        _create_event(
            team=self.team,
            distinct_id="distinct_id",
            event=event_name,
            properties={"label": "string", "value": "s"},
        )
        _create_event(
            team=self.team,
            distinct_id="distinct_id",
            event=event_name,
            properties={"label": "empty_string", "value": ""},
        )
        _create_event(
            team=self.team,
            distinct_id="distinct_id",
            event=event_name,
            properties={"label": "null", "value": None},
        )
        _create_event(
            team=self.team,
            distinct_id="distinct_id",
            event=event_name,
            properties={"label": "not_set"},
        )
        _create_event(
            team=self.team,
            distinct_id="distinct_id",
            event=event_name,
            properties={"label": "int", "value": 1},
        )

        # update this test if we add more modes
        assert {e.value for e in PropertyGroupsMode} == {
            PropertyGroupsMode.DISABLED,
            PropertyGroupsMode.ENABLED,
            PropertyGroupsMode.OPTIMIZED,
        }

        def assert_result_is_equal(expr: str, labels):
            hogql_expr = parse_expr(expr)

            query = parse_select(
                "select properties.label as label from events where event = {event} and properties.value in {expr} order by label asc",
                placeholders={"expr": hogql_expr, "event": ast.Constant(value=event_name)},
            )

            disabled_context = HogQLContext(
                team_id=self.team.pk,
                enable_select_queries=True,
                modifiers=HogQLQueryModifiers(
                    materializationMode=MaterializationMode.AUTO,
                    propertyGroupsMode=PropertyGroupsMode.DISABLED,
                ),
            )
            enabled_context = HogQLContext(
                team_id=self.team.pk,
                enable_select_queries=True,
                modifiers=HogQLQueryModifiers(
                    materializationMode=MaterializationMode.AUTO,
                    propertyGroupsMode=PropertyGroupsMode.ENABLED,
                ),
            )
            optimized_context = HogQLContext(
                team_id=self.team.pk,
                enable_select_queries=True,
                modifiers=HogQLQueryModifiers(
                    materializationMode=MaterializationMode.AUTO,
                    propertyGroupsMode=PropertyGroupsMode.OPTIMIZED,
                ),
            )

            disabled_response = execute_hogql_query(
                query=query, team=self.team, context=disabled_context, modifiers=disabled_context.modifiers
            )
            enabled_response = execute_hogql_query(
                query=query, team=self.team, context=enabled_context, modifiers=enabled_context.modifiers
            )
            optimized_response = execute_hogql_query(
                query=query, team=self.team, context=optimized_context, modifiers=optimized_context.modifiers
            )

            assert disabled_response.clickhouse and enabled_response.clickhouse and optimized_response.clickhouse
            assert "properties_group_custom" not in disabled_response.clickhouse
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert "properties_group_custom" not in enabled_response.clickhouse
                assert "properties_group_custom" not in optimized_response.clickhouse
                assert "events.properties." in enabled_response.clickhouse
                assert "events.properties." in optimized_response.clickhouse
            else:
                assert "properties_group_custom" in enabled_response.clickhouse
                assert "properties_group_custom" in optimized_response.clickhouse
            assert {row[0] for row in disabled_response.results} == labels
            assert {row[0] for row in enabled_response.results} == labels
            assert {row[0] for row in optimized_response.results} == labels

        assert_result_is_equal("1", {"int"})
        assert_result_is_equal("'1'", {"int"})  # this feels wrong, but at least it's consistent
        assert_result_is_equal("'s'", {"string"})
        assert_result_is_equal("''", {"empty_string"})
        assert_result_is_equal("NULL", {"null", "not_set"})
        assert_result_is_equal("('s')", {"string"})
        assert_result_is_equal("('s', 's')", {"string"})
        assert_result_is_equal("['s', 's']", {"string"})
        assert_result_is_equal("(NULL)", {"null", "not_set"})
        assert_result_is_equal("(NULL, NULL, NULL)", {"null", "not_set"})
        assert_result_is_equal("[NULL, NULL, NULL]", {"null", "not_set"})
        assert_result_is_equal("('s', 1)", {"string", "int"})
        assert_result_is_equal("('s', '')", {"string", "empty_string"})
        assert_result_is_equal("'null'", set())
        assert_result_is_equal("'NULL'", set())
        assert_result_is_equal("[]", set())

    def test_property_groups_select_with_aliases(self):
        def build_context(property_groups_mode: PropertyGroupsMode) -> HogQLContext:
            return HogQLContext(
                team_id=self.team.pk,
                enable_select_queries=True,
                modifiers=HogQLQueryModifiers(
                    materializationMode=MaterializationMode.AUTO,
                    propertyGroupsMode=property_groups_mode,
                ),
            )

        parsed = parse_select("SELECT properties.file_type AS ft FROM events WHERE ft = 'image/svg'")
        printed, _ = prepare_and_print_ast(parsed, build_context(PropertyGroupsMode.OPTIMIZED), dialect="clickhouse")
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert printed == (
                f"SELECT {self._json_dynamic_property_expr('file_type')} AS ft "
                f"FROM {self._events_table_ref()} "
                f"WHERE and(equals(events.team_id, {self.team.pk}), "
                "ifNull(equals(CAST(events.properties.file_type, 'Nullable(String)'), %(hogql_val_0)s), 0)) "
                "LIMIT 50000"
            )
            assert "properties_group_custom" not in printed
        else:
            assert printed == (
                "SELECT if(has(events.properties_group_custom, %(hogql_val_0)s), events.properties_group_custom[%(hogql_val_1)s], NULL) AS ft "
                "FROM events "
                f"WHERE and(equals(events.team_id, {self.team.pk}), equals(events.properties_group_custom[%(hogql_val_2)s], %(hogql_val_3)s)) "
                "LIMIT 50000"
            )

        # TODO: Ideally we'd be able to optimize queries that compare aliases, but this is a bit tricky since we need
        # the ability to resolve the field back to the aliased expression (if one exists) to determine whether or not
        # the condition can be optimized (and possibly just inline the aliased value to make things easier for the
        # analyzer.) Until then, this should just use the direct (simple) property group access method.
        parsed = parse_select("SELECT properties.file_type AS ft, 'image/svg' as ft2 FROM events WHERE ft = ft2")
        assert (
            prepare_and_print_ast(parsed, build_context(PropertyGroupsMode.OPTIMIZED), dialect="clickhouse")[0]
            == prepare_and_print_ast(parsed, build_context(PropertyGroupsMode.ENABLED), dialect="clickhouse")[0]
        )

    def _print_shadowed_alias_query(self) -> str:
        # Two aliases share the name `a`: the outer one is a property read, the inner one is `event`. The inner
        # `WHERE a = 'v'` must compare the inner alias — never the outer query's property.
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(
                materializationMode=MaterializationMode.AUTO,
                propertyGroupsMode=PropertyGroupsMode.OPTIMIZED,
            ),
        )
        parsed = parse_select(
            "SELECT properties.file_type AS a FROM events WHERE event IN (SELECT event AS a FROM events WHERE a = 'v')"
        )
        printed, _ = prepare_and_print_ast(parsed, context, dialect="clickhouse")
        return printed

    def test_property_alias_shadowed_in_subquery_is_not_rebound(self):
        printed = self._print_shadowed_alias_query()
        inner = printed.split("SELECT", 2)[2]
        assert "properties_group_custom" not in inner, f"inner alias rebound to the outer property:\n{printed}"
        assert "equals(a," in inner, f"expected the inner comparison to stay on the inner alias:\n{printed}"

    def test_materialized_property_alias_shadowed_in_subquery_is_not_rebound(self):
        with materialized("events", "file_type"):
            printed = self._print_shadowed_alias_query()
        inner = printed.split("SELECT", 2)[2]
        assert "file_type" not in inner, f"inner alias rebound to the outer materialized property:\n{printed}"
        assert "equals(a," in inner, f"expected the inner comparison to stay on the inner alias:\n{printed}"

    def test_methods(self):
        self.assertEqual(self._expr("count()"), "count()")
        self.assertEqual(self._expr("count(distinct event)"), "count(DISTINCT events.event)")
        self.assertEqual(
            self._expr("countIf(distinct event, 1 == 2)"),
            "countIf(DISTINCT events.event, 0)",
        )
        self.assertEqual(self._expr("sumIf(1, 1 == 2)"), "sumIf(1, 0)")

    @parameterized.expand(
        [
            ("hogql", "sha1('abc')"),
            ("clickhouse", "lower(hex(SHA1(%(hogql_val_0)s)))"),
            ("postgres", "encode(public.digest(convert_to(%(hogql_val_0)s, 'UTF8'), 'sha1'), 'hex')"),
            ("duckdb", "sha1(%(hogql_val_0)s)"),
            ("mysql", "sha1(CONVERT(%(hogql_val_0)s USING utf8mb4))"),
            ("snowflake", "sha1(%(hogql_val_0)s)"),
            ("redshift", "sha1(%(hogql_val_0)s)"),
            ("trino", "lower(to_hex(sha1(to_utf8(CAST('abc' AS VARCHAR)))))"),
        ]
    )
    def test_sha1_dialects(self, dialect: HogQLDialect, expected: str) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database(),
            restricted_properties=set(),
            enable_select_queries=True,
            direct_postgres_connection_metadata={"pgcrypto_schema": "public"},
            modifiers=HogQLQueryModifiers(
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
            ),
        )
        query = parse_select("SELECT sha1('abc')")
        prepared = prepare_ast_for_printing(query, context=context, dialect=dialect)
        assert isinstance(prepared, ast.SelectQuery)
        assert print_prepared_ast(prepared.select[0], context=context, dialect=dialect, stack=[prepared]) == expected

    @parameterized.expand(
        [
            (f"{dialect}_{count}", dialect, arguments, error.format(count=count))
            for dialect, error in (
                ("hogql", "Function 'sha1' expects 1 argument, found {count}"),
                ("clickhouse", "Function 'sha1' requires exactly 1 argument"),
                ("postgres", "Function 'sha1' expects 1 argument, found {count}"),
                ("duckdb", "Function 'sha1' expects 1 argument, found {count}"),
                ("mysql", "Function 'sha1' expects 1 argument, found {count}"),
                ("snowflake", "Function 'sha1' expects 1 argument, found {count}"),
                ("redshift", "Function 'sha1' expects 1 argument, found {count}"),
                ("trino", "[TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED] sha1 expects exactly 1 argument in Trino mode."),
            )
            for count, arguments in ((0, ""), (2, "'abc', 'def'"))
        ]
    )
    def test_sha1_argument_count(self, _name: str, dialect: HogQLDialect, arguments: str, expected_error: str) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database(),
            restricted_properties=set(),
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
            ),
        )
        with pytest.raises(QueryError) as exc:
            prepare_and_print_ast(parse_select(f"SELECT sha1({arguments}) AS digest"), context, dialect)
        assert str(exc.value) == expected_error

    @parameterized.expand(
        [
            (
                "not_discovered",
                {},
                "Refresh this PostgreSQL connection's schemas to check for the pgcrypto extension before using sha1.",
            ),
            (
                "not_installed",
                {"pgcrypto_schema": None},
                "Function 'sha1' requires the pgcrypto extension on this PostgreSQL connection. "
                "Install pgcrypto and refresh the connection's schemas.",
            ),
        ]
    )
    def test_sha1_postgres_requires_optional_extension(self, _name, metadata, expected_error) -> None:
        context = HogQLContext(
            database=Database(),
            restricted_properties=set(),
            enable_select_queries=True,
            direct_postgres_connection_metadata=metadata,
        )
        with pytest.raises(QueryError) as exc:
            prepare_and_print_ast(parse_select("SELECT sha1('abc')"), context, "postgres")
        assert str(exc.value) == expected_error

    def test_functions(self):
        context = HogQLContext(team_id=self.team.pk)  # inline values

        self.assertEqual(self._expr("abs(1)"), "abs(1)")
        self.assertEqual(self._expr("sha1(event)"), "lower(hex(SHA1(events.event)))")
        self.assertEqual(self._expr("max2(1,2)"), "max2(1, 2)")
        self.assertEqual(self._expr("greatest(1, 2, 3)"), "greatest(1, 2, 3)")
        self.assertEqual(self._expr("least(1, 2, 3)"), "least(1, 2, 3)")
        self.assertEqual(self._expr("toInt('1')", context), "accurateCastOrNull(%(hogql_val_0)s, %(hogql_val_1)s)")
        self.assertEqual(self._expr("toFloat('1.3')", context), "accurateCastOrNull(%(hogql_val_2)s, %(hogql_val_3)s)")
        self.assertEqual(
            self._expr("toUUID('470f9b15-ff43-402a-af9f-2ed7c526a6cf')", context),
            "accurateCastOrNull(%(hogql_val_4)s, %(hogql_val_5)s)",
        )
        self.assertEqual(
            self._expr("toDecimal('3.14', 2)", context), "accurateCastOrNull(%(hogql_val_6)s, %(hogql_val_7)s)"
        )
        # Single-arg toFloatOrDefault is degenerate; rewritten to toFloatOrZero for ClickHouse.
        self.assertEqual(self._expr("toFloatOrDefault('1.5')", context), "toFloat64OrZero(%(hogql_val_8)s)")
        self.assertEqual(
            self._expr("toDecimal('3.14', 10)", context), "accurateCastOrNull(%(hogql_val_9)s, %(hogql_val_10)s)"
        )
        self.assertEqual(
            [context.values["hogql_val_7"], context.values["hogql_val_10"]], ["Decimal64(2)", "Decimal64(10)"]
        )
        self.assertEqual(self._expr("quantile(0.95)( event )"), "quantile(0.95)(events.event)")

        self.assertEqual(self._expr("groupArraySample(5)(event)"), "groupArraySample(5)(events.event)")
        self.assertEqual(self._expr("groupArraySample(5, 123456)(event)"), "groupArraySample(5, 123456)(events.event)")
        self.assertEqual(
            self._expr("groupArraySampleIf(5)(event, event is not null)"),
            "groupArraySampleIf(5)(events.event, isNotNull(events.event))",
        )
        self.assertEqual(
            self._expr("groupArraySampleIf(5, 123456)(event, event is not null)"),
            "groupArraySampleIf(5, 123456)(events.event, isNotNull(events.event))",
        )
        self.assertEqual(
            self._expr("groupArraySortedIf(2)(tuple(negate(toUnixTimestamp64Milli(timestamp)), uuid), 1)"),
            "groupArraySortedIf(2)(tuple(negate(toUnixTimestamp64Milli(toTimeZone(events.timestamp, %(hogql_val_0)s))), events.uuid), 1)",
        )
        self.assertEqual(self._expr("groupArraySorted(2)(event)"), "groupArraySorted(2)(events.event)")

    @parameterized.expand(
        [
            ("toBool", "toBool(uuid)", "accurateCastOrNull(events.uuid, %(hogql_val_0)s)"),
            ("every", "every(uuid)", "accurateCastOrNull(min(events.uuid), 'Bool')"),
        ]
    )
    def test_to_bool_is_null_safe(self, _name: str, expr: str, expected: str) -> None:
        # Boolean casts must not hard-fail on non-boolean input (e.g. a UUID-shaped string).
        # They route through accurateCastOrNull so unparseable values become NULL instead
        # of raising "Cannot parse boolean value here" and failing the whole query.
        self.assertEqual(self._expr(expr), expected)

    @parameterized.expand(
        [
            ("toFloatOrNull('1.3')", "toFloat('1.3')"),
            ("toFloat64OrNull('1.3')", "toFloat('1.3')"),
            ("toFloat64(event)", "toFloat(event)"),
            ("toFloat64OrZero(event)", "toFloatOrZero(event)"),
            ("toFloat64OrDefault(event, 1.5)", "toFloatOrDefault(event, 1.5)"),
            ("toFloat64OrDefault(event)", "toFloatOrDefault(event)"),
            ("toInt64(event)", "toInt(event)"),
            ("toInt64OrNull(event)", "toInt(event)"),
            ("toIntOrNull(event)", "toInt(event)"),
            ("toInt64OrZero(event)", "toIntOrZero(event)"),
            ("toInt64OrDefault(event, 3)", "toIntOrDefault(event, 3)"),
            ("toInt64OrDefault(event)", "toIntOrDefault(event)"),
            ("parseDateTimeBestEffortOrNull(event)", "parseDateTimeBestEffort(event)"),
            ("toDateTimeOrNull(event)", "toDateTime(event)"),
            ("toDateOrNull(timestamp)", "toDate(timestamp)"),
            ("toTimezone(timestamp, 'UTC')", "toTimeZone(timestamp, 'UTC')"),
            ("toStartOfFiveMinute(timestamp)", "toStartOfFiveMinutes(timestamp)"),
            ("trimBoth(event)", "trim(event)"),
            ("leftUTF8(event, 2)", "left(event, 2)"),
            ("rightUTF8(event, 2)", "right(event, 2)"),
        ]
    )
    def test_clickhouse_spelling_aliases_print_as_hogql_names(self, alias_expr: str, hogql_expr: str) -> None:
        alias_context = HogQLContext(team_id=self.team.pk)
        hogql_context = HogQLContext(team_id=self.team.pk)
        self.assertEqual(self._expr(alias_expr, alias_context), self._expr(hogql_expr, hogql_context))
        self.assertEqual(alias_context.values, hogql_context.values)

    @parameterized.expand(
        [
            ("SHA256(event)", "lower(hex(SHA256(events.event)))"),
            (
                "toUnixTimestamp64Micro(timestamp)",
                "toUnixTimestamp64Micro(toTimeZone(events.timestamp, %(hogql_val_0)s))",
            ),
        ]
    )
    def test_clickhouse_functions_print(self, expr: str, expected: str) -> None:
        self.assertEqual(self._expr(expr), expected)

    def test_expr_parse_errors(self):
        self._assert_expr_error("", "Empty query")
        self._assert_expr_error("avg(bla)", "Unable to resolve field: bla")
        self._assert_expr_error("count(1,2,3,4)", "Aggregation 'count' expects at most 1 argument, found 4")
        self._assert_expr_error("countIf()", "Aggregation 'countIf' expects at least 1 argument, found 0")
        self._assert_expr_error(
            "countIf(2,3,4)",
            "Aggregation 'countIf' expects at most 2 arguments, found 3",
        )
        self._assert_expr_error("uniq()", "Aggregation 'uniq' expects at least 1 argument, found 0")
        self._assert_expr_error(
            "quantile(event)",
            "Aggregation 'quantile' requires parameters in addition to arguments",
        )
        self._assert_expr_error(
            "quantile()(event)",
            "Aggregation 'quantile' expects 1 parameter, found 0",
        )
        self._assert_expr_error(
            "quantile(0.5, 2)(event)",
            "Aggregation 'quantile' expects 1 parameter, found 2",
        )
        self._assert_expr_error("sparkline()", "Function 'sparkline' expects 1 argument, found 0")
        self._assert_expr_error("sha1()", "Function 'sha1' expects 1 argument, found 0")
        self._assert_expr_error("sha1('a', 'b')", "Function 'sha1' expects 1 argument, found 2")
        self._assert_expr_error("hamburger(event)", "Unsupported function call 'hamburger(...)'")
        self._assert_expr_error("mad(event)", "Unsupported function call 'mad(...)'")
        self._assert_expr_error(
            "noway(event)",
            "Unsupported function call 'noway(...)'. Perhaps you meant 'now(...)'?",
        )
        self._assert_expr_error(
            "tostring(event)",
            "Unsupported function call 'tostring(...)'. Perhaps you meant 'toString(...)'?",
        )
        self._assert_expr_error(
            "toInt8OrNull(event)",
            "Unsupported function call 'toInt8OrNull(...)'. Perhaps you meant 'toIntOrNull(...)'?",
        )
        self._assert_expr_error(
            "toUInt32(event)",
            "Unsupported function call 'toUInt32(...)'. Perhaps you meant 'toInt(...)'?",
        )
        self._assert_expr_error(
            "int(event)",
            "Unsupported function call 'int(...)'. Perhaps you meant 'toInt(...)'?",
        )
        self._assert_expr_error(
            "float(event)",
            "Unsupported function call 'float(...)'. Perhaps you meant 'toFloat(...)'?",
        )
        self._assert_expr_error(
            "string(event)",
            "Unsupported function call 'string(...)'. Perhaps you meant 'toString(...)'?",
        )
        self._assert_expr_error(
            "uuid(event)",
            "Unsupported function call 'uuid(...)'. Perhaps you meant 'toUUID(...)'?",
        )
        self._assert_expr_error("yeet.the.cloud", "Unable to resolve field: yeet")
        self._assert_expr_error("chipotle", "Unable to resolve field: chipotle")
        self._assert_expr_error(
            "avg(avg(properties.bla))",
            "Aggregation 'avg' cannot be nested inside another aggregation 'avg'.",
        )
        self.assertEqual(  # does not error through subqueries
            "avg((select avg(properties.bla) from events))",
            "avg((select avg(properties.bla) from events))",
        )
        self._assert_expr_error("person.chipotle", "Field not found: chipotle")
        self._assert_expr_error("properties.0", "SQL indexes start from one, not from zero. E.g: array.1")
        self._assert_expr_error(
            "properties.id.0",
            "SQL indexes start from one, not from zero. E.g: array.1",
        )
        self._assert_expr_error(
            "event as `as%d`",
            'The HogQL identifier "as%d" is not permitted as it contains the "%" character',
        )

    @parameterized.expand([["percentile_cont"], ["percentile_disc"]])
    def test_percentile_within_group_printer(self, function_name: str):
        self.assertEqual(
            self._expr(f"{function_name}(0.5) within group (order by event desc)", dialect="hogql"),
            f"{function_name}(0.5) WITHIN GROUP (ORDER BY event DESC)",
        )

    @parameterized.expand([["percentile_cont"], ["percentile_disc"]])
    def test_percentile_within_group_parse_errors(self, function_name: str):
        self._assert_expr_error(
            f"{function_name}(0.5)",
            f"Aggregation '{function_name}' requires WITHIN GROUP",
        )
        self._assert_expr_error(
            f"{function_name}(0.5) within group (order by event desc)",
            f"Aggregation '{function_name}' with WITHIN GROUP is not supported in ClickHouse dialect",
        )

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=True)
    def test_expr_parse_errors_poe_on(self):
        # VirtualTable
        self._assert_expr_error("person", "Can't select a table when a column is expected: person")

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_expr_parse_errors_poe_off(self):
        # LazyTable
        self._assert_expr_error("person", "Can't select a table when a column is expected: person")

    def test_expr_syntax_errors(self):
        self._assert_expr_error("(", "no viable alternative at input '('")
        self._assert_expr_error("())", "mismatched input ')' expecting '->'")
        self._assert_expr_error("(3 57", "no viable alternative at input '(3 57'")
        self._assert_expr_error("select query from events", "mismatched input 'query' expecting <EOF>")
        self._assert_expr_error("this makes little sense", "mismatched input 'makes' expecting <EOF>")
        self._assert_expr_error("1;2", "mismatched input ';' expecting <EOF>")
        self._assert_expr_error("b.a(bla)", "You can only call simple functions in HogQL, not expressions")
        self._assert_expr_error("a -> { print(2) }", "You can not use placeholders here")

    def test_boolean_and_optimization(self):
        self.assertEqual(
            self._expr("team_id=1 AND 1 AND event='name'"),
            "and(equals(events.team_id, 1), equals(events.event, %(hogql_val_0)s))",
        )
        self.assertEqual(
            self._expr("team_id=1 AND 1"),
            "equals(events.team_id, 1)",
        )
        self.assertEqual(
            self._expr("team_id=1 AND 0"),
            "0",
        )
        self.assertEqual(
            self._expr("team_id=1 AND (1=1 AND event='name')"),
            "and(equals(events.team_id, 1), equals(events.event, %(hogql_val_0)s))",
        )
        self.assertEqual(
            self._expr("team_id=1 AND (0=1 AND event='name')"),
            "0",
        )

    def test_boolean_or_optimization(self):
        self.assertEqual(
            self._expr("team_id=1 OR 0 OR event='name'"),
            "or(equals(events.team_id, 1), equals(events.event, %(hogql_val_0)s))",
        )
        self.assertEqual(
            self._expr("team_id=1 OR 0"),
            "equals(events.team_id, 1)",
        )
        self.assertEqual(
            self._expr("team_id=1 OR 1"),
            "1",
        )
        self.assertEqual(
            self._expr("team_id=1 OR (1=1 OR event='name')"),
            "1",
        )
        self.assertEqual(
            self._expr("team_id=1 OR (0=1 OR event='name')"),
            "or(equals(events.team_id, 1), equals(events.event, %(hogql_val_0)s))",
        )

    def test_logic(self):
        self.assertEqual(
            self._expr("event or timestamp"),
            "or(events.event, toTimeZone(events.timestamp, %(hogql_val_0)s))",
        )
        self.assertEqual(
            self._expr("properties.bla and properties.bla2"),
            (
                f"and({self._json_dynamic_property_expr('bla')}, {self._json_dynamic_property_expr('bla2')})"
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else "and(replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', ''), replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_1)s), ''), 'null'), '^\"|\"$', ''))"
            ),
        )
        self.assertEqual(
            self._expr("event or timestamp or count()"),
            "or(events.event, toTimeZone(events.timestamp, %(hogql_val_0)s), count())",
        )
        self.assertEqual(
            self._expr("event or timestamp or true or count()"),
            "1",
        )
        self.assertEqual(
            self._expr("event or not timestamp"),
            "or(events.event, not(toTimeZone(events.timestamp, %(hogql_val_0)s)))",
        )

    def test_comparisons(self):
        context = HogQLContext(team_id=self.team.pk)
        self.assertEqual(self._expr("event == 'E'", context), "equals(events.event, %(hogql_val_0)s)")
        self.assertEqual(
            self._expr("event != 'E'", context),
            "notEquals(events.event, %(hogql_val_1)s)",
        )
        self.assertEqual(self._expr("event > 'E'", context), "greater(events.event, %(hogql_val_2)s)")
        self.assertEqual(
            self._expr("event >= 'E'", context),
            "greaterOrEquals(events.event, %(hogql_val_3)s)",
        )
        self.assertEqual(self._expr("event < 'E'", context), "less(events.event, %(hogql_val_4)s)")
        self.assertEqual(
            self._expr("event <= 'E'", context),
            "lessOrEquals(events.event, %(hogql_val_5)s)",
        )
        self.assertEqual(self._expr("event like 'E'", context), "like(events.event, %(hogql_val_6)s)")
        self.assertEqual(
            self._expr("event not like 'E'", context),
            "notLike(events.event, %(hogql_val_7)s)",
        )
        self.assertEqual(
            self._expr("event ilike 'E'", context),
            "ilike(events.event, %(hogql_val_8)s)",
        )
        self.assertEqual(
            self._expr("event not ilike 'E'", context),
            "notILike(events.event, %(hogql_val_9)s)",
        )
        self.assertEqual(self._expr("event in 'E'", context), "in(events.event, %(hogql_val_10)s)")
        self.assertEqual(
            self._expr("event not in 'E'", context),
            "notIn(events.event, %(hogql_val_11)s)",
        )
        self.assertEqual(self._expr("event ~ 'E'", context), "match(events.event, %(hogql_val_12)s)")
        self.assertEqual(self._expr("event =~ 'E'", context), "match(events.event, %(hogql_val_13)s)")
        self.assertEqual(
            self._expr("event !~ 'E'", context),
            "not(match(events.event, %(hogql_val_14)s))",
        )
        self.assertEqual(
            self._expr("event ~* 'E'", context),
            "match(events.event, concat('(?i)', %(hogql_val_15)s))",
        )
        self.assertEqual(
            self._expr("event =~* 'E'", context),
            "match(events.event, concat('(?i)', %(hogql_val_16)s))",
        )
        self.assertEqual(
            self._expr("event !~* 'E'", context),
            "not(match(events.event, concat('(?i)', %(hogql_val_17)s)))",
        )

    def test_comments(self):
        context = HogQLContext(team_id=self.team.pk)
        self.assertEqual(self._expr("event -- something", context), "events.event")

    def test_values(self):
        context = HogQLContext(team_id=self.team.pk)
        self.assertEqual(self._expr("event == 'E'", context), "equals(events.event, %(hogql_val_0)s)")
        self.assertEqual(context.values, {"hogql_val_0": "E"})
        self.assertEqual(
            self._expr("coalesce(4.2, 5, 'lol', 'hoo')", context),
            "coalesce(4.2, 5, %(hogql_val_1)s, %(hogql_val_2)s)",
        )
        self.assertEqual(
            context.values,
            {"hogql_val_0": "E", "hogql_val_1": "lol", "hogql_val_2": "hoo"},
        )

    def test_alias_keywords(self):
        self._assert_expr_error(
            "1 as team_id",
            '"team_id" cannot be an alias or identifier, as it\'s a reserved keyword',
        )
        self._assert_expr_error(
            "1 as true",
            '"true" cannot be an alias or identifier, as it\'s a reserved keyword',
        )
        self._assert_select_error(
            "select 1 as team_id from events",
            '"team_id" cannot be an alias or identifier, as it\'s a reserved keyword',
        )
        self.assertEqual(
            self._select("select 1 as `-- select team_id` from events"),
            self._with_active_events_table(
                f"SELECT 1 AS `-- select team_id` FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    @parameterized.expand(
        [
            # Injection-shaped strings — whitespace / punctuation makes them obviously not identifiers.
            ("sql_injection", "; DROP TABLE events --"),
            ("union_injection", "current_date UNION SELECT 1"),
            ("whitespace", "current date"),
            ("special_chars", "now()"),
            ("empty_string", ""),
            # Python-valid identifiers outside `VALID_KEYWORD_NAMES` — would emit unquoted as arbitrary ClickHouse tokens if the gate only checked `isidentifier()`.
            ("python_identifier_but_not_keyword", "hello"),
            ("looks_like_keyword_uppercase", "CURRENT_DATE"),
            ("dunder_attr", "__class__"),
            ("sql_keyword_select", "SELECT"),
        ]
    )
    def test_keyword_rejects_invalid_names(self, _name: str, keyword_name: str):
        # `Keyword.__post_init__` rejects at construction; `visit_keyword` re-checks at print time (defense-in-depth catches the `setattr` bypass path).
        with self.assertRaises((ValueError, QueryError)):
            node = ast.Keyword(name=keyword_name)
            context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
            select_query = ast.SelectQuery(select=[node], select_from=ast.JoinExpr(table=ast.Field(chain=["events"])))
            print_prepared_ast(node, context=context, dialect="clickhouse", stack=[select_query])

    @parameterized.expand(
        [
            ("current_date",),
            ("current_time",),
            ("current_timestamp",),
            ("localtime",),
            ("localtimestamp",),
        ]
    )
    def test_keyword_accepts_valid_names(self, keyword_name: str):
        # The five names in `ast.VALID_KEYWORD_NAMES`, kept in sync with `resolver.POSTGRES_KEYWORD_TYPES` via import-time assert.
        ast.Keyword(name=keyword_name)

    def test_keyword_printer_rejects_setattr_bypass(self):
        # `setattr`-after-construction skips `__post_init__`; the printer's allowlist re-check stops the bypass.
        node = ast.Keyword(name="current_date")
        node.name = "; DROP TABLE events --"
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        select_query = ast.SelectQuery(select=[node], select_from=ast.JoinExpr(table=ast.Field(chain=["events"])))
        with self.assertRaises(QueryError):
            print_prepared_ast(node, context=context, dialect="clickhouse", stack=[select_query])

    def test_case_when(self):
        self.assertEqual(self._expr("case when 1 then 2 else 3 end"), "if(1, 2, 3)")

    def test_case_when_many(self):
        self.assertEqual(
            self._expr("case when 1 then 2 when 3 then 4 else 5 end"),
            "multiIf(1, 2, 3, 4, 5)",
        )

    def test_case_when_case(self):
        self.assertEqual(
            self._expr("case 0 when 1 then 2 when 3 then 4 else 5 end"),
            "caseWithExpression(0, 1, 2, 3, 4, 5)",
        )

    @parameterized.expand(
        [
            ("searched_case", "case when 1 then 2 end", "if(1, 2, NULL)"),
            ("simple_case", "case 0 when 1 then 2 end", "caseWithExpression(0, 1, 2, NULL)"),
        ]
    )
    def test_case_without_else(self, _name: str, expression: str, expected: str):
        self.assertEqual(self._expr(expression), expected)

    def test_select(self):
        self.assertEqual(self._select("select 1"), f"SELECT 1 LIMIT {MAX_SELECT_RETURNED_ROWS}")
        self.assertEqual(self._select("select 1 + 2"), f"SELECT plus(1, 2) LIMIT {MAX_SELECT_RETURNED_ROWS}")
        self.assertEqual(self._select("select 1 + 2, 3"), f"SELECT plus(1, 2), 3 LIMIT {MAX_SELECT_RETURNED_ROWS}")
        self.assertEqual(
            self._select("select 1 + 2, 3 + 4 from events"),
            self._with_active_events_table(
                f"SELECT plus(1, 2), plus(3, 4) FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_select_alias(self):
        # currently not supported!
        self.assertEqual(self._select("select 1 as b"), f"SELECT 1 AS b LIMIT {MAX_SELECT_RETURNED_ROWS}")
        self.assertEqual(
            self._select("select 1 from events as e"),
            (
                f"SELECT 1 FROM events_json AS e WHERE equals(e.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
                if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
                else f"SELECT 1 FROM events AS e WHERE equals(e.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_select_alias_shared_type_chain(self) -> None:
        aliases = [f"tuple(e{i - 1}, e{i - 1}) AS e{i}" for i in range(1, 41)]
        query = f"SELECT event AS e0, {', '.join(aliases)}, count() FROM events GROUP BY e40"
        context = HogQLContext(
            team_id=self.team.pk,
            database=Database.create_for(team=self.team),
            enable_select_queries=True,
        )

        printed, _ = prepare_and_print_ast(parse_select(query), context, "clickhouse")

        self.assertEqual(
            printed,
            f"SELECT events.event AS e0, {', '.join(aliases)}, count() AS `count()` FROM {self._events_table_ref()} "
            f"WHERE equals(events.team_id, {self.team.pk}) GROUP BY e40 LIMIT {MAX_SELECT_RETURNED_ROWS}",
        )

    def test_select_from(self):
        self.assertEqual(
            self._select("select 1 from events"),
            self._with_active_events_table(
                f"SELECT 1 FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self._assert_query_error("select 1 from other", "Unknown table `other`.")

    @parameterized.expand(
        [
            ("SELECT * FROM numbers(10)",),
            ("SELECT * FROM numbers(2, 5) AS n",),
        ]
    )
    def test_unresolved_hogql_keeps_table_function_arguments(self, query: str) -> None:
        assert parse_select(query).to_hogql() == query

    def test_select_from_placeholder(self):
        self.assertEqual(
            self._select(
                "select 1 from {placeholder}",
                placeholders={"placeholder": ast.Field(chain=["events"])},
            ),
            self._with_active_events_table(
                f"SELECT 1 FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        with self.assertRaises(QueryError) as error_context:
            (
                self._select(
                    "select 1 from {placeholder}",
                    placeholders={
                        "placeholder": ast.CompareOperation(
                            left=ast.Constant(value=1),
                            right=ast.Constant(value=1),
                            op=ast.CompareOperationOp.Eq,
                        )
                    },
                ),
            )
        self.assertEqual(
            str(error_context.exception),
            "A CompareOperation cannot be used as a SELECT source",
        )

    def test_select_cross_join(self):
        self.assertEqual(
            self._select("select 1 from events cross join raw_groups"),
            self._with_active_events_table(
                f"SELECT 1 FROM events CROSS JOIN groups WHERE and(equals(groups.team_id, {self.team.pk}), equals(events.team_id, {self.team.pk})) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select("select 1 from events, raw_groups"),
            self._with_active_events_table(
                f"SELECT 1 FROM events CROSS JOIN groups WHERE and(equals(groups.team_id, {self.team.pk}), equals(events.team_id, {self.team.pk})) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    @parameterized.expand(
        [
            ("select_query", "SELECT 1 FROM events CROSS JOIN (SELECT 1)"),
            ("select_set_query", "SELECT 1 FROM events CROSS JOIN (SELECT 1 UNION ALL SELECT 2)"),
        ]
    )
    def test_select_cross_join_subquery_uses_generated_alias(self, _name: str, query: str) -> None:
        self.assertIn("AS __join_1", self._select(query))

    def test_select_cross_join_subquery_avoids_later_alias(self) -> None:
        printed = self._select("SELECT 1 FROM events CROSS JOIN (SELECT 1) CROSS JOIN events AS __join_1")

        self.assertIn("AS __join_2", printed)

    def test_left_join_team_id_in_on_clause(self):
        # LEFT JOINs should have team_id in ON clause, not WHERE, to preserve LEFT JOIN semantics
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)

        select_query = ast.SelectQuery(
            select=[ast.Constant(value=1)],
            select_from=ast.JoinExpr(
                table=ast.Field(chain=["events"]),
                next_join=ast.JoinExpr(
                    join_type="LEFT JOIN",
                    table=ast.Field(chain=["events"]),
                    alias="e2",
                    constraint=ast.JoinConstraint(
                        expr=ast.CompareOperation(
                            op=ast.CompareOperationOp.Eq,
                            left=ast.Field(chain=["events", "event"]),
                            right=ast.Field(chain=["e2", "event"]),
                        ),
                        constraint_type="ON",
                    ),
                ),
            ),
        )

        prepared = cast(
            ast.SelectQuery,
            prepare_ast_for_printing(select_query, context=context, dialect="clickhouse", stack=[select_query]),
        )
        result = print_prepared_ast(prepared, context=context, dialect="clickhouse", stack=[])

        # The main events table should have its team_id filter in WHERE
        where_start = result.find("WHERE")
        where_clause = result[where_start:] if where_start != -1 else ""
        self.assertIn(f"equals(events.team_id, {self.team.pk})", where_clause)

        # The LEFT JOINed table (alias 'e2') should have team_id in ON clause, NOT in WHERE
        on_start = result.find("ON")
        on_clause = result[on_start:where_start] if on_start != -1 and where_start != -1 else ""
        self.assertIn(f"equals(e2.team_id, {self.team.pk})", on_clause)
        self.assertNotIn("e2.team_id", where_clause)

    def test_inner_join_team_id_in_where_clause(self):
        # INNER JOINs should still have team_id in WHERE clause (current behavior)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)

        select_query = ast.SelectQuery(
            select=[ast.Constant(value=1)],
            select_from=ast.JoinExpr(
                table=ast.Field(chain=["events"]),
                next_join=ast.JoinExpr(
                    join_type="JOIN",
                    table=ast.Field(chain=["events"]),
                    alias="e2",
                    constraint=ast.JoinConstraint(
                        expr=ast.CompareOperation(
                            op=ast.CompareOperationOp.Eq,
                            left=ast.Field(chain=["events", "event"]),
                            right=ast.Field(chain=["e2", "event"]),
                        ),
                        constraint_type="ON",
                    ),
                ),
            ),
        )

        prepared = cast(
            ast.SelectQuery,
            prepare_ast_for_printing(select_query, context=context, dialect="clickhouse", stack=[select_query]),
        )
        result = print_prepared_ast(prepared, context=context, dialect="clickhouse", stack=[])

        # Both tables should have team_id filters in the WHERE clause for INNER JOIN
        where_start = result.find("WHERE")
        where_clause = result[where_start:] if where_start != -1 else ""
        self.assertIn(f"equals(events.team_id, {self.team.pk})", where_clause)
        self.assertIn(f"equals(e2.team_id, {self.team.pk})", where_clause)

    @parameterized.expand(
        [
            ("gte", ast.CompareOperationOp.GtEq),
            ("gt", ast.CompareOperationOp.Gt),
            ("lte", ast.CompareOperationOp.LtEq),
            ("lt", ast.CompareOperationOp.Lt),
            ("not_eq", ast.CompareOperationOp.NotEq),
            ("eq", ast.CompareOperationOp.Eq),
        ],
    )
    def test_join_comparison_op_does_not_emit_query_level_analyzer_setting(
        self, _name: str, op: ast.CompareOperationOp
    ):
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        settings = HogQLGlobalSettings()

        select_query = ast.SelectQuery(
            select=[ast.Constant(value=1)],
            select_from=ast.JoinExpr(
                table=ast.Field(chain=["events"]),
                next_join=ast.JoinExpr(
                    join_type="LEFT JOIN",
                    table=ast.Field(chain=["events"]),
                    alias="e2",
                    constraint=ast.JoinConstraint(
                        expr=ast.CompareOperation(
                            op=op,
                            left=ast.Field(chain=["events", "event"]),
                            right=ast.Field(chain=["e2", "event"]),
                        ),
                        constraint_type="ON",
                    ),
                ),
            ),
        )

        prepared = cast(
            ast.SelectQuery,
            prepare_ast_for_printing(select_query, context=context, dialect="clickhouse", stack=[select_query]),
        )
        result = print_prepared_ast(prepared, context=context, dialect="clickhouse", stack=[], settings=settings)

        self.assertNotIn("enable_analyzer=1", result)

    @parameterized.expand(
        [
            (
                "bare_column_table_join",
                "SELECT q1.event FROM events AS q1 INNER JOIN events AS q2 USING event",
                "ON equals(q1.event, q2.event)",
            ),
            (
                "cte_join",
                "WITH exposed AS (SELECT event, distinct_id FROM events), "
                "first_event AS (SELECT event, distinct_id FROM events) "
                "SELECT e.distinct_id FROM exposed AS e JOIN first_event AS f USING (distinct_id)",
                "ON equals(e.distinct_id, f.distinct_id)",
            ),
            (
                "multiple_columns_subquery_join",
                "SELECT a.event FROM (SELECT event, distinct_id FROM events) AS a "
                "JOIN (SELECT event, distinct_id FROM events) AS b USING (event, distinct_id)",
                "ON and(equals(a.event, b.event), equals(a.distinct_id, b.distinct_id))",
            ),
            (
                "aliasless_subquery_right_join",
                "SELECT a.event FROM events AS a JOIN (SELECT event FROM events) USING event",
                "AS __using_join_1 ON equals(a.event, __using_join_1.event)",
            ),
            (
                "aliasless_subquery_left_join",
                "SELECT 1 FROM (SELECT event FROM events) JOIN events AS e USING event",
                "ON equals(__using_join_1.event, e.event)",
            ),
            (
                "aliasless_subqueries_both_sides",
                "SELECT 1 FROM (SELECT event FROM events) JOIN (SELECT event FROM events) USING event",
                "AS __using_join_2 ON equals(__using_join_1.event, __using_join_2.event)",
            ),
        ],
    )
    def test_join_using_desugars_to_on_constraint(self, _name: str, query: str, expected_constraint: str):
        printed = self._select(query)
        self.assertIn(expected_constraint, printed)
        self.assertNotIn("USING", printed)

    def test_join_using_unknown_right_column_raises(self):
        with self.assertRaisesMessage(
            QueryError, "Unable to resolve USING column 'event' on the right-hand table \"b\" of the join"
        ):
            self._select(
                "SELECT a.event FROM (SELECT event FROM events) AS a "
                "JOIN (SELECT distinct_id FROM events) AS b USING event"
            )

    def test_select_array_join(self):
        self.assertEqual(
            self._select("select 1, a from events array join [1,2,3] as a"),
            self._with_active_events_table(
                f"SELECT 1, a FROM events ARRAY JOIN [1, 2, 3] AS a WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select("select 1, a, [1,2,3] as nums from events array join nums as a"),
            self._with_active_events_table(
                f"SELECT 1, a, [1, 2, 3] AS nums FROM events ARRAY JOIN nums AS a WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select("select 1, a from events left array join [1,2,3] as a"),
            self._with_active_events_table(
                f"SELECT 1, a FROM events LEFT ARRAY JOIN [1, 2, 3] AS a WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select("select 1, a from events inner array join [1,2,3] as a"),
            self._with_active_events_table(
                f"SELECT 1, a FROM events INNER ARRAY JOIN [1, 2, 3] AS a WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_select_positional_join(self):
        result = self._select("select 1 from events positional join groups")
        self.assertIn("POSITIONAL JOIN", result)

    def test_select_where(self):
        self.assertEqual(
            self._select("select 1 from events where 1 == 1"),
            self._with_active_events_table(
                f"SELECT 1 FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

        self.assertEqual(
            self._select("select 1 from events where 1 == 2"),
            self._with_active_events_table(f"SELECT 1 FROM events WHERE 0 LIMIT {MAX_SELECT_RETURNED_ROWS}"),
        )

    def test_function_filter_prints(self):
        result = self._select("select sum(event) filter (where event = 'a') from events")
        self.assertIn("FILTER (WHERE", result)

    def test_with_clause_before_parens_select_set_prints(self):
        self.assertEqual(
            self._select("WITH cte AS (SELECT 1 AS a) (SELECT a FROM cte UNION ALL SELECT a FROM cte)"),
            "WITH cte AS (SELECT 1 AS a) SELECT cte.a AS a FROM cte LIMIT 50000 UNION ALL SELECT cte.a AS a FROM cte LIMIT 50000",
        )

        self.assertEqual(
            self._select("select 1 from events where event='name'"),
            self._with_active_events_table(
                f"SELECT 1 FROM events WHERE and(equals(events.team_id, {self.team.pk}), equals(events.event, %(hogql_val_0)s)) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_select_having(self):
        self.assertEqual(
            self._select("select 1 from events having 1 == 2"),
            self._with_active_events_table(
                f"SELECT 1 FROM events WHERE equals(events.team_id, {self.team.pk}) HAVING 0 LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_select_qualify_not_supported_in_clickhouse(self):
        self._assert_select_error(
            "select row_number() OVER () as rn from events qualify rn = 1",
            "QUALIFY is not supported in the 'clickhouse' dialect",
        )

    def test_select_prewhere(self):
        self.assertEqual(
            self._select("select 1 from events prewhere 1 == 2 where 2 == 3"),
            self._with_active_events_table(f"SELECT 1 FROM events PREWHERE 0 WHERE 0 LIMIT {MAX_SELECT_RETURNED_ROWS}"),
        )
        self.assertEqual(
            self._select("select 1 from events prewhere 1 == 2"),
            self._with_active_events_table(
                f"SELECT 1 FROM events PREWHERE 0 WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select("select 1 from events prewhere 1 == 2 where event='name'"),
            self._with_active_events_table(
                f"SELECT 1 FROM events PREWHERE 0 WHERE and(equals(events.team_id, {self.team.pk}), equals(events.event, %(hogql_val_0)s)) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_select_order_by(self):
        self.assertEqual(
            self._select("select event from events order by event"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) ORDER BY events.event ASC LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select("select event from events order by event desc"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) ORDER BY events.event DESC LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select("select event from events order by event desc, timestamp"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) ORDER BY events.event DESC, events.timestamp ASC LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    @parameterized.expand(
        [
            ("bare_column", "SELECT event FROM events ORDER BY timestamp DESC", "ORDER BY events.timestamp DESC"),
            ("table_alias", "SELECT e.event FROM events AS e ORDER BY e.timestamp", "ORDER BY e.timestamp ASC"),
            (
                "select_alias",
                "SELECT timestamp AS ts FROM events ORDER BY ts DESC",
                "ORDER BY events.timestamp DESC",
            ),
            (
                "function_over_column",
                "SELECT event FROM events ORDER BY toStartOfDay(timestamp) DESC",
                "ORDER BY toStartOfDay(toTimeZone(events.timestamp, %(hogql_val_0)s)) DESC",
            ),
            (
                "select_alias_of_function",
                "SELECT toDate(timestamp) AS day FROM events ORDER BY day DESC",
                "ORDER BY day DESC",
            ),
            (
                "group_by",
                "SELECT timestamp, count() FROM events GROUP BY timestamp ORDER BY timestamp DESC",
                "ORDER BY toTimeZone(events.timestamp, %(hogql_val_2)s) DESC",
            ),
            (
                "with_fill",
                "SELECT timestamp FROM events ORDER BY timestamp WITH FILL",
                "ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) ASC WITH FILL",
            ),
            (
                "with_fill_on_a_later_key",
                "SELECT timestamp, event FROM events ORDER BY timestamp, event WITH FILL",
                "ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) ASC, events.event ASC WITH FILL",
            ),
            (
                "group_by_all",
                "SELECT timestamp AS ts, count() FROM events GROUP BY ALL ORDER BY timestamp DESC",
                "ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) DESC",
            ),
            (
                "scalar_subquery_alias",
                "WITH (SELECT inner_events.timestamp FROM events AS inner_events LIMIT 1) AS cutoff SELECT event FROM events ORDER BY cutoff",
                "ORDER BY cutoff ASC",
            ),
            (
                "hidden_alias_before_visible_alias",
                "SELECT timestamp, created_at AS timestamp FROM events ORDER BY timestamp",
                "ORDER BY events.created_at ASC",
            ),
            (
                "array_join_alias",
                "SELECT events.timestamp FROM events ARRAY JOIN [1, 2] AS timestamp ORDER BY timestamp",
                "ORDER BY timestamp ASC",
            ),
            (
                "other_table",
                "SELECT key FROM groups ORDER BY created_at DESC",
                "ORDER BY groups.created_at DESC",
            ),
            (
                "distinct",
                "SELECT DISTINCT timestamp FROM events ORDER BY timestamp DESC",
                "ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) DESC",
            ),
            (
                "select_alias_shadowing_column",
                "SELECT toStartOfDay(timestamp) AS timestamp FROM events ORDER BY timestamp DESC",
                "ORDER BY timestamp DESC",
            ),
            (
                "limit_by",
                "SELECT event FROM events ORDER BY timestamp DESC LIMIT 1 BY timestamp",
                "ORDER BY events.timestamp DESC LIMIT 1  BY toTimeZone(events.timestamp, %(hogql_val_0)s)",
            ),
        ]
    )
    def test_order_by_datetime_column_sorts_by_stored_value(self, _name: str, query: str, expected_order_by: str):
        self.team.timezone = "US/Pacific"
        self.team.save()

        self.assertIn(expected_order_by, self._select(query))

    @parameterized.expand(
        [
            (
                "bare_column",
                True,
                "SELECT event FROM events ORDER BY timestamp DESC LIMIT 10",
                "ORDER BY toDate(events.timestamp) DESC, events.timestamp DESC LIMIT 10",
            ),
            (
                "table_alias",
                True,
                "SELECT e.event FROM events AS e ORDER BY e.timestamp ASC LIMIT 10",
                "ORDER BY toDate(e.timestamp) ASC, e.timestamp ASC LIMIT 10",
            ),
            (
                "subquery_with_its_own_limit",
                True,
                "SELECT event FROM (SELECT event FROM events ORDER BY timestamp DESC LIMIT 10)",
                "ORDER BY toDate(events.timestamp) DESC, events.timestamp DESC LIMIT 10)",
            ),
            (
                "cte_with_its_own_limit",
                True,
                "WITH recent AS (SELECT event FROM events ORDER BY timestamp DESC LIMIT 10) SELECT event FROM recent",
                "ORDER BY toDate(events.timestamp) DESC, events.timestamp DESC LIMIT 10)",
            ),
            (
                "off_by_default",
                False,
                "SELECT event FROM events ORDER BY timestamp DESC LIMIT 10",
                "ORDER BY events.timestamp DESC LIMIT 10",
            ),
        ]
    )
    def test_order_by_events_timestamp_reads_in_sort_key_order(
        self, _name: str, opted_in: bool, query: str, expected_order_by: str
    ):
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        if opted_in:
            context.order_events_reads_by_sort_key = True

        printed = self._select(query, context)

        self.assertIn(expected_order_by, printed)

    @parameterized.expand(
        [
            [
                "bare",
                "select event from events order by event WITH FILL",
                "ORDER BY events.event ASC WITH FILL",
            ],
            [
                "from_to_step",
                "select event from events order by event WITH FILL FROM 0 TO 10 STEP 1",
                "ORDER BY events.event ASC WITH FILL FROM 0 TO 10 STEP 1",
            ],
            [
                "desc_from_to",
                "select event from events order by event DESC WITH FILL FROM 0 TO 10",
                "ORDER BY events.event DESC WITH FILL FROM 0 TO 10",
            ],
            [
                "interpolate",
                "select event, distinct_id from events order by event WITH FILL FROM 'a' TO 'z' INTERPOLATE (distinct_id AS 0)",
                "ORDER BY events.event ASC WITH FILL FROM %(hogql_val_0)s TO %(hogql_val_1)s INTERPOLATE (`events.distinct_id` AS 0)",
            ],
            [
                "naked_interpolate",
                "select event from events order by event WITH FILL FROM 0 TO 10 INTERPOLATE",
                "ORDER BY events.event ASC WITH FILL FROM 0 TO 10 INTERPOLATE",
            ],
            [
                "interpolate_no_as",
                "select event, distinct_id from events order by event WITH FILL FROM 0 TO 10 INTERPOLATE (distinct_id)",
                "ORDER BY events.event ASC WITH FILL FROM 0 TO 10 INTERPOLATE (`events.distinct_id`)",
            ],
        ]
    )
    def test_select_order_by_with_fill(self, _name: str, query: str, expected_fragment: str):
        result = self._select(query)
        self.assertIn(expected_fragment, result)

    def test_select_limit(self):
        self.assertEqual(
            self._select("select event from events limit 10"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 10"
            ),
        )
        self.assertEqual(
            self._select("select event from events limit 1000000"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select("select event from events limit (select 100000000)"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT min2({MAX_SELECT_RETURNED_ROWS}, (SELECT 100000000))"
            ),
        )

        self.assertEqual(
            self._select("select event from events limit (select 100000000) with ties"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT min2({MAX_SELECT_RETURNED_ROWS}, (SELECT 100000000)) WITH TIES"
            ),
        )

    def test_select_limit_with_posthog_ai_context(self):
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, limit_context=LimitContext.POSTHOG_AI)
        self.assertEqual(
            self._select("select 1 limit 1000", context=context),
            f"SELECT 1 LIMIT {MAX_SELECT_POSTHOG_AI_LIMIT}",
        )

    def test_select_offset(self):
        # Only the default limit if OFFSET is specified alone
        self.assertEqual(
            self._select("select event from events offset 10"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS} OFFSET 10"
            ),
        )
        self.assertEqual(
            self._select("select event from events limit 10 offset 10"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 10 OFFSET 10"
            ),
        )
        self.assertEqual(
            self._select("select event from events limit 10 offset 0"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 10 OFFSET 0"
            ),
        )
        self.assertEqual(
            self._select("select event from events limit 10 with ties offset 0"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 10 WITH TIES OFFSET 0"
            ),
        )

        self.assertEqual(
            self._select("select event from (select event from events offset 10)"),
            self._with_active_events_table(
                f"SELECT event AS event FROM (SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) OFFSET 10) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_select_limit_by(self):
        self.assertEqual(
            self._select("select event from events limit 10 offset 0 by 1,event"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 10 OFFSET 0 BY 1, events.event LIMIT 50000"
            ),
        )

    def test_select_group_by(self):
        self.assertEqual(
            self._select("select event from events group by event, timestamp"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) GROUP BY events.event, toTimeZone(events.timestamp, %(hogql_val_0)s) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    @parameterized.expand(
        [
            (
                "grouping_sets",
                "select event, distinct_id, count() as c from events group by grouping sets ((event), (distinct_id), ())",
                "GROUP BY GROUPING SETS ((events.event), (events.distinct_id), ())",
            ),
            (
                "grouping_mask",
                "select grouping(event, distinct_id) as mask, count() as c from events group by grouping sets ((event), (distinct_id), ())",
                "grouping(events.event, events.distinct_id) AS mask",
            ),
            (
                "cube",
                "select event, distinct_id, count() as c from events group by cube(event, distinct_id)",
                "GROUP BY CUBE(events.event, events.distinct_id)",
            ),
            (
                "rollup",
                "select event, distinct_id, count() as c from events group by rollup(event, distinct_id)",
                "GROUP BY ROLLUP(events.event, events.distinct_id)",
            ),
        ]
    )
    def test_select_group_by_mode(self, _name: str, input_sql: str, expected_fragment: str):
        result = self._select(input_sql)
        self.assertIn(expected_fragment, result)

    def test_select_distinct(self):
        self.assertEqual(
            self._select("select distinct event from events group by event, timestamp"),
            self._with_active_events_table(
                f"SELECT DISTINCT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) GROUP BY events.event, toTimeZone(events.timestamp, %(hogql_val_0)s) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_select_subquery(self):
        self.assertEqual(
            self._select("SELECT event from (select distinct event from events group by event, timestamp)"),
            self._with_active_events_table(
                f"SELECT event AS event FROM (SELECT DISTINCT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) GROUP BY events.event, toTimeZone(events.timestamp, %(hogql_val_0)s)) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select("SELECT event from (select distinct event from events group by event, timestamp) e"),
            self._with_active_events_table(
                f"SELECT e.event AS event FROM (SELECT DISTINCT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) GROUP BY events.event, toTimeZone(events.timestamp, %(hogql_val_0)s)) AS e LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_select_union_all(self):
        self.assertEqual(
            self._select("SELECT events.event FROM events UNION ALL SELECT events.event FROM events WHERE 1 = 2"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS} UNION ALL SELECT events.event AS event FROM events WHERE 0 LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select(
                "SELECT events.event FROM events UNION ALL SELECT events.event FROM events WHERE 1 = 1 UNION ALL SELECT events.event FROM events WHERE 1 = 1"
            ),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS} UNION ALL SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS} UNION ALL SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            self._select("SELECT 1 UNION ALL (SELECT 1 UNION ALL SELECT 1) UNION ALL SELECT 1"),
            f"SELECT 1 LIMIT {MAX_SELECT_RETURNED_ROWS} UNION ALL (SELECT 1 UNION ALL SELECT 1) UNION ALL SELECT 1 LIMIT {MAX_SELECT_RETURNED_ROWS}",
        )
        self.assertEqual(
            self._select("SELECT 1 UNION ALL SELECT 1 UNION ALL SELECT 1 UNION ALL SELECT 1"),
            f"SELECT 1 LIMIT {MAX_SELECT_RETURNED_ROWS} UNION ALL SELECT 1 LIMIT {MAX_SELECT_RETURNED_ROWS} UNION ALL SELECT 1 LIMIT {MAX_SELECT_RETURNED_ROWS} UNION ALL SELECT 1 LIMIT {MAX_SELECT_RETURNED_ROWS}",
        )
        self.assertEqual(
            self._select("SELECT 1 FROM (SELECT 1 UNION ALL SELECT 1)"),
            f"SELECT 1 FROM (SELECT 1 UNION ALL SELECT 1) LIMIT {MAX_SELECT_RETURNED_ROWS}",
        )

    def test_select_sample(self):
        self.assertEqual(
            self._select("SELECT events.event FROM events SAMPLE 1"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

        self.assertEqual(
            self._select("SELECT events.event FROM events SAMPLE 0.1 OFFSET 1/10"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events SAMPLE 0.1 OFFSET 1/10 WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

        self.assertEqual(
            self._select("SELECT events.event FROM events SAMPLE 2/78 OFFSET 999"),
            self._with_active_events_table(
                f"SELECT events.event AS event FROM events SAMPLE 2/78 OFFSET 999 WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

        with override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=False):
            context = HogQLContext(
                team_id=self.team.pk,
                enable_select_queries=True,
                modifiers=HogQLQueryModifiers(personsArgMaxVersion=PersonsArgMaxVersion.V2),
            )
            query = self._select(
                "SELECT events.event FROM events SAMPLE 2/78 OFFSET 999 JOIN persons ON persons.id=events.person_id",
                context,
            )
            self.assertEqual(
                query,
                self._with_active_events_table(
                    f"SELECT events.event AS event FROM events SAMPLE 2/78 OFFSET 999 LEFT OUTER JOIN (SELECT "
                    "argMax(person_distinct_id_overrides.person_id, person_distinct_id_overrides.version) AS person_id, "
                    "person_distinct_id_overrides.distinct_id AS distinct_id FROM person_distinct_id_overrides WHERE "
                    f"equals(person_distinct_id_overrides.team_id, {self.team.pk}) GROUP BY person_distinct_id_overrides.distinct_id "
                    "HAVING equals(argMax(person_distinct_id_overrides.is_deleted, person_distinct_id_overrides.version), 0) "
                    "SETTINGS optimize_aggregation_in_order=1) AS events__override ON equals(events.distinct_id, events__override.distinct_id) "
                    f"JOIN (SELECT person.id AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), "
                    "in(tuple(person.id, person.version), (SELECT person.id AS id, max(person.version) AS version "
                    f"FROM person WHERE equals(person.team_id, {self.team.pk}) GROUP BY person.id "
                    "HAVING and(equals(argMax(person.is_deleted, person.version), 0), "
                    "less(argMax(toTimeZone(person.created_at, %(hogql_val_0)s), person.version), "
                    "plus(now64(6, %(hogql_val_1)s), toIntervalDay(1))))))) "
                    "SETTINGS optimize_aggregation_in_order=1) AS persons ON equals(persons.id, if(not(empty(events__override.distinct_id)), "
                    f"events__override.person_id, events.person_id)) WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
                ),
            )

            context = HogQLContext(
                team_id=self.team.pk,
                enable_select_queries=True,
                modifiers=HogQLQueryModifiers(personsArgMaxVersion=PersonsArgMaxVersion.V2),
            )
            # A SAMPLE on a lazy table is dropped when the table expands into a subquery: ClickHouse
            # rejects SAMPLE on a subquery, and sampling a pre-aggregated table is meaningless.
            self.assertEqual(
                self._select(
                    "SELECT events.event FROM events SAMPLE 2/78 OFFSET 999 JOIN persons SAMPLE 0.1 ON persons.id=events.person_id",
                    context,
                ),
                self._with_active_events_table(
                    f"SELECT events.event AS event FROM events SAMPLE 2/78 OFFSET 999 LEFT OUTER JOIN (SELECT "
                    "argMax(person_distinct_id_overrides.person_id, person_distinct_id_overrides.version) AS person_id, "
                    "person_distinct_id_overrides.distinct_id AS distinct_id FROM person_distinct_id_overrides WHERE "
                    f"equals(person_distinct_id_overrides.team_id, {self.team.pk}) GROUP BY person_distinct_id_overrides.distinct_id "
                    "HAVING equals(argMax(person_distinct_id_overrides.is_deleted, person_distinct_id_overrides.version), 0) "
                    "SETTINGS optimize_aggregation_in_order=1) AS events__override ON equals(events.distinct_id, events__override.distinct_id) "
                    f"JOIN (SELECT person.id AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), "
                    "in(tuple(person.id, person.version), (SELECT person.id AS id, max(person.version) AS version "
                    f"FROM person WHERE equals(person.team_id, {self.team.pk}) GROUP BY person.id "
                    "HAVING and(equals(argMax(person.is_deleted, person.version), 0), "
                    "less(argMax(toTimeZone(person.created_at, %(hogql_val_0)s), person.version), "
                    "plus(now64(6, %(hogql_val_1)s), toIntervalDay(1))))))) "
                    "SETTINGS optimize_aggregation_in_order=1) AS persons ON equals(persons.id, if(not(empty(events__override.distinct_id)), "
                    f"events__override.person_id, events.person_id)) WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
                ),
            )

        with override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False):
            context = HogQLContext(
                team_id=self.team.pk,
                enable_select_queries=True,
                modifiers=HogQLQueryModifiers(personsArgMaxVersion=PersonsArgMaxVersion.V2),
            )
            expected = self._select(
                "SELECT events.event FROM events SAMPLE 2/78 OFFSET 999 JOIN persons ON persons.id=events.person_id",
                context,
            )
            self.assertEqual(
                expected,
                self._with_active_events_table(
                    f"SELECT events.event AS event FROM events SAMPLE 2/78 OFFSET 999 JOIN (SELECT person.id AS id FROM person WHERE "
                    f"and(equals(person.team_id, {self.team.pk}), in(tuple(person.id, person.version), (SELECT person.id AS id, "
                    f"max(person.version) AS version FROM person WHERE equals(person.team_id, {self.team.pk}) GROUP BY person.id "
                    f"HAVING and(equals(argMax(person.is_deleted, person.version), 0), less(argMax(toTimeZone(person.created_at, "
                    f"%(hogql_val_0)s), person.version), plus(now64(6, %(hogql_val_1)s), toIntervalDay(1))))))) SETTINGS optimize_aggregation_in_order=1) "
                    f"AS persons ON equals(persons.id, events.person_id) WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
                ),
            )

            context = HogQLContext(
                team_id=self.team.pk,
                enable_select_queries=True,
                modifiers=HogQLQueryModifiers(personsArgMaxVersion=PersonsArgMaxVersion.V2),
            )
            # SAMPLE on the lazy persons table is dropped once it expands into a subquery.
            expected = self._select(
                "SELECT events.event FROM events SAMPLE 2/78 OFFSET 999 JOIN persons SAMPLE 0.1 ON persons.id=events.person_id",
                context,
            )
            self.assertEqual(
                expected,
                self._with_active_events_table(
                    f"SELECT events.event AS event FROM events SAMPLE 2/78 OFFSET 999 JOIN (SELECT person.id AS id FROM person WHERE "
                    f"and(equals(person.team_id, {self.team.pk}), in(tuple(person.id, person.version), (SELECT person.id AS id, "
                    f"max(person.version) AS version FROM person WHERE equals(person.team_id, {self.team.pk}) GROUP BY person.id "
                    f"HAVING and(equals(argMax(person.is_deleted, person.version), 0), less(argMax(toTimeZone(person.created_at, "
                    f"%(hogql_val_0)s), person.version), plus(now64(6, %(hogql_val_1)s), toIntervalDay(1))))))) SETTINGS optimize_aggregation_in_order=1) "
                    f"AS persons ON equals(persons.id, events.person_id) WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
                ),
            )

    def test_count_distinct(self):
        self.assertEqual(
            self._select("SELECT count(distinct event) as count FROM events"),
            self._with_active_events_table(
                f"SELECT count(DISTINCT events.event) AS count FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_count_distinct_function(self):
        self.assertEqual(
            self._select("SELECT countDistinct(event) as count FROM events"),
            self._with_active_events_table(
                f"SELECT countDistinct(events.event) AS count FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_count_star(self):
        self.assertEqual(
            self._select("SELECT count(*) as count FROM events"),
            self._with_active_events_table(
                f"SELECT count(*) AS count FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_count_if_distinct(self):
        self.assertEqual(
            self._select("SELECT countIf(distinct event, event like '%a%') as count FROM events"),
            self._with_active_events_table(
                f"SELECT countIf(DISTINCT events.event, like(events.event, %(hogql_val_0)s)) AS count FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_print_timezone(self):
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=Database(None, WeekStartDay.SUNDAY),
        )
        context.database.get_table("events").fields["test_date"] = DateDatabaseField(name="test_date")  # type: ignore

        self.assertEqual(
            self._select(
                "SELECT now() as a, toDateTime(timestamp) as b, toDate(test_date) as c, toDateTime('2020-02-02') as d, toDateTime('2020-02-02 12:25') as e FROM events",
                context,
            ),
            self._with_active_events_table(
                f"SELECT now64(6, %(hogql_val_0)s) AS a, toDateTime(toTimeZone(events.timestamp, %(hogql_val_1)s), %(hogql_val_2)s) AS b, toDate(events.test_date) AS c, toDateTime(%(hogql_val_3)s, %(hogql_val_4)s) AS d, parseDateTime64BestEffort(%(hogql_val_5)s, 6, %(hogql_val_6)s) AS e FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            context.values,
            {
                "hogql_val_0": "UTC",
                "hogql_val_1": "UTC",
                "hogql_val_2": "UTC",
                "hogql_val_3": "2020-02-02",
                "hogql_val_4": "UTC",
                "hogql_val_5": "2020-02-02 12:25",
                "hogql_val_6": "UTC",
            },
        )

    def test_print_timezone_custom(self):
        self.team.timezone = "Europe/Brussels"
        self.team.save()
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        self.assertEqual(
            self._select(
                "SELECT now() as a, toDateTime(timestamp) as b, toDateTime('2020-02-02') as c FROM events",
                context,
            ),
            self._with_active_events_table(
                f"SELECT now64(6, %(hogql_val_0)s) AS a, toDateTime(toTimeZone(events.timestamp, %(hogql_val_1)s), %(hogql_val_2)s) AS b, toDateTime(%(hogql_val_3)s, %(hogql_val_4)s) AS c FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            context.values,
            {
                "hogql_val_0": "Europe/Brussels",
                "hogql_val_1": "Europe/Brussels",
                "hogql_val_2": "Europe/Brussels",
                "hogql_val_3": "2020-02-02",
                "hogql_val_4": "Europe/Brussels",
            },
        )

    @parameterized.expand([("=",), ("!=",), (">",), ("<",), (">=",), ("<=",)])
    def test_zoned_datetime_string_compared_to_timestamp_is_inlined_as_datetime(self, op: str):
        # ClickHouse can't parse 'Z'/offset datetime strings, so they are parsed in Python and inlined.
        printed = self._select(f"SELECT count() FROM events WHERE timestamp {op} '2026-06-30T09:59:12.988000Z'")
        assert "toDateTime64('2026-06-30 09:59:12.988000', 6, 'UTC')" in printed, printed
        assert "BestEffort" not in printed, printed

    def test_zoned_datetime_string_instant_converted_to_team_timezone(self):
        # The inlined literal must be the same instant converted to the team timezone.
        self.team.timezone = "US/Pacific"
        self.team.save()
        printed = self._select("SELECT count() FROM events WHERE timestamp > '2026-06-30T09:59:12.988000Z'")
        assert "toDateTime64('2026-06-30 02:59:12.988000', 6, 'US/Pacific')" in printed, printed

    @parameterized.expand(
        [
            ("events", "timestamp = '2026-06-30 09:59:12'"),  # no timezone, ClickHouse handles it
            ("events", "timestamp = '2026-06-30'"),
            ("events", "event = '2026-06-30T09:59:12.988000Z'"),  # String column
            ("events", "timestamp = '2026-30-06T00:00:00Z'"),  # looks zoned but invalid, still errors loudly
            ("exchange_rate", "date = '2026-06-30T09:59:12.988000Z'"),  # Date column, left alone
        ]
    )
    def test_datetime_string_comparison_stays_bare(self, table: str, where: str):
        # Only valid timezone-carrying strings compared to DateTime fields get inlined.
        printed = self._select(f"SELECT count() FROM {table} WHERE {where}")
        assert "2026" not in printed, printed
        assert "BestEffort" not in printed, printed

    def test_print_timezone_gibberish(self):
        self.team.timezone = "Europe/PostHogLandia"
        self.team.save()

        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        with self.assertRaises(ValueError) as error_context:
            self._select(
                "SELECT now(), toDateTime(timestamp), toDateTime('2020-02-02') FROM events",
                context,
            )
        self.assertEqual(str(error_context.exception), "Unknown timezone: 'Europe/PostHogLandia'")

    def test_to_datetime_does_not_double_parse_datetime_property(self):
        PropertyDefinition.objects.create(
            team=self.team, name="dt_prop", property_type="DateTime", type=PropertyDefinition.Type.EVENT
        )
        printed = self._expr("toDateTime(properties.dt_prop)")
        # The property-type swapper already wraps a DateTime property in toDateTime;
        # an outer toDateTime must not re-parse the resulting datetime.
        self.assertEqual(printed.count("parseDateTime64BestEffortOrNull"), 1, printed)

    def test_to_datetime_does_not_double_parse_aliased_datetime_property(self):
        PropertyDefinition.objects.create(
            team=self.team, name="dt_prop", property_type="DateTime", type=PropertyDefinition.Type.EVENT
        )
        # The toDateTime arg is an Alias whose declared type is stale after the
        # swapper rewrites the inner DateTime property; the printer must look
        # through the Alias to resolve the already-a-datetime overload.
        printed = self._expr("toDateTime(properties.dt_prop AS d)")
        self.assertEqual(printed.count("parseDateTime64BestEffortOrNull"), 1, printed)

    @parameterized.expand(
        [
            ("toDate(toDateTime(200000) - toDateTime(100000))", "toDate(toFloat64(minus("),
            ("toDateTime(toDateTime(200000) - toDateTime(100000))", "toDateTime(toFloat64(minus("),
            ("toDate(toDate(timestamp) - toDate(timestamp))", "toDate(minus("),
        ]
    )
    def test_date_conversion_of_a_duration_uses_the_plain_constructor(self, expression: str, expected_prefix: str):
        # The parsers behind these names take only strings (code 43). A datetime duration is a
        # Decimal once the timestamps are DateTime64, which the constructors reject too (code 44).
        printed = self._expr(expression)
        assert "toDateOrNull" not in printed, printed
        assert "parseDateTime64BestEffort" not in printed, printed
        assert printed.startswith(expected_prefix), printed

    @parameterized.expand(
        [
            (
                "aggregated_array",
                "SELECT toDate(d) AS day FROM (SELECT groupArrayIf(timestamp, event = 'a') AS ds FROM events) ARRAY JOIN ds AS d",
                "toDate(d)",
            ),
            (
                "nullable_items",
                "SELECT toDate(d) AS day FROM (SELECT [toDateTime('2026-10-18 12:00:00'), NULL] AS ds) ARRAY JOIN ds AS d",
                "toDate(d)",
            ),
            (
                "where_clause",
                "SELECT 1 FROM (SELECT groupArray(timestamp) AS ds FROM events) ARRAY JOIN ds AS d WHERE toDate(d) = today()",
                "toDate(d)",
            ),
            (
                "tuple_item",
                "SELECT toDate(p.2) AS day FROM (SELECT groupArray((event, timestamp)) AS ps FROM events) ARRAY JOIN ps AS p",
                "toDate(p.2)",
            ),
            (
                "tuple_lambda",
                "SELECT arrayMap((e, t) -> toDate(t), groupArray(event), groupArray(timestamp)) AS days FROM events",
                "toDate(t)",
            ),
            (
                "string_items",
                "SELECT toDate(d) AS day FROM (SELECT groupArray(toString(timestamp)) AS ds FROM events) ARRAY JOIN ds AS d",
                "toDateOrNull(d)",
            ),
        ]
    )
    def test_date_conversion_of_an_array_join_item_uses_the_item_type(self, _name: str, query: str, expected: str):
        printed = self._select(query)
        assert expected in printed, printed

    @parameterized.expand(
        [
            ("toStartOfMinute",),
            ("toStartOfHour",),
            ("toStartOfDay",),
            ("toStartOfWeek",),
            ("toStartOfMonth",),
            ("toStartOfQuarter",),
            ("toStartOfYear",),
            ("toStartOfISOYear",),
        ]
    )
    def test_to_datetime_of_start_of_interval_uses_the_plain_constructor(self, trunc_func: str):
        # Funnel trends wrap the interval bucket in toDateTime, and the parser rejects a Date (code 43).
        printed = self._expr(f"toDateTime({trunc_func}(timestamp))")
        assert "parseDateTime64BestEffort" not in printed, printed
        assert printed.startswith(f"toDateTime({trunc_func}("), printed

    def test_window_functions(self):
        self.assertEqual(
            self._select(
                "SELECT distinct_id, min(timestamp) over win1 as timestamp FROM events WINDOW win1 as (PARTITION by distinct_id ORDER BY timestamp DESC ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)"
            ),
            self._with_active_events_table(
                f"SELECT events.distinct_id AS distinct_id, min(toTimeZone(events.timestamp, %(hogql_val_0)s)) OVER win1 AS timestamp FROM events WHERE equals(events.team_id, {self.team.pk}) WINDOW win1 AS (PARTITION BY events.distinct_id ORDER BY timestamp DESC ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_postgres_compatible_lag_and_lead_functions(self):
        # Simple example without ROWS
        self.assertEqual(
            self._select("SELECT distinct_id, lag(timestamp) OVER (ORDER BY timestamp) FROM events"),
            self._with_active_events_table(
                f"SELECT events.distinct_id AS distinct_id, lagInFrame(toNullable(toTimeZone(events.timestamp, %(hogql_val_0)s))) OVER (ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) ASC ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000"
            ),
        )
        self.assertEqual(
            self._select("SELECT distinct_id, lead(timestamp) OVER (ORDER BY timestamp) FROM events"),
            self._with_active_events_table(
                f"SELECT events.distinct_id AS distinct_id, leadInFrame(toNullable(toTimeZone(events.timestamp, %(hogql_val_0)s))) OVER (ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) ASC ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000"
            ),
        )
        # Example with ROWS specified
        self.assertEqual(
            self._select(
                "SELECT distinct_id, lag(timestamp) OVER (ORDER BY timestamp ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING) FROM events"
            ),
            self._with_active_events_table(
                f"SELECT events.distinct_id AS distinct_id, lagInFrame(toNullable(toTimeZone(events.timestamp, %(hogql_val_0)s))) OVER (ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) ASC ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING) FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000"
            ),
        )
        self.assertEqual(
            self._select(
                "SELECT distinct_id, lead(timestamp) OVER (ORDER BY timestamp ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING) FROM events"
            ),
            self._with_active_events_table(
                f"SELECT events.distinct_id AS distinct_id, leadInFrame(toNullable(toTimeZone(events.timestamp, %(hogql_val_0)s))) OVER (ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) ASC ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING) FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000"
            ),
        )
        # Example with named windows
        self.assertEqual(
            self._select(
                "SELECT distinct_id, lag(timestamp) over win1 as prev_ts FROM events WINDOW win1 as (PARTITION by distinct_id ORDER BY timestamp)"
            ),
            self._with_active_events_table(
                f"SELECT events.distinct_id AS distinct_id, lagInFrame(toNullable(toTimeZone(events.timestamp, %(hogql_val_0)s))) OVER (PARTITION BY events.distinct_id ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) ASC ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS prev_ts FROM events WHERE equals(events.team_id, {self.team.pk}) WINDOW win1 AS (PARTITION BY events.distinct_id ORDER BY toTimeZone(events.timestamp, %(hogql_val_2)s) ASC) LIMIT 50000"
            ),
        )
        # Example with multiple named windows, to make sure we don't add ROWS BETWEEN for non lag/lead functions
        self.assertEqual(
            self._select(
                "SELECT distinct_id, lag(timestamp) over win1 as prev_ts, min(timestamp) over win1 as min_ts FROM events WINDOW win1 as (PARTITION by distinct_id ORDER BY timestamp)"
            ),
            self._with_active_events_table(
                f"SELECT events.distinct_id AS distinct_id, lagInFrame(toNullable(toTimeZone(events.timestamp, %(hogql_val_0)s))) OVER (PARTITION BY events.distinct_id ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) ASC ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS prev_ts, min(toTimeZone(events.timestamp, %(hogql_val_2)s)) OVER win1 AS min_ts FROM events WHERE equals(events.team_id, {self.team.pk}) WINDOW win1 AS (PARTITION BY events.distinct_id ORDER BY toTimeZone(events.timestamp, %(hogql_val_3)s) ASC) LIMIT 50000"
            ),
        )
        # Simple example with partiton by
        # Simple example with partition by
        self.assertEqual(
            self._select(
                "SELECT distinct_id, lag(timestamp) OVER (PARTITION BY distinct_id ORDER BY timestamp) FROM events"
            ),
            self._with_active_events_table(
                f"SELECT events.distinct_id AS distinct_id, lagInFrame(toNullable(toTimeZone(events.timestamp, %(hogql_val_0)s))) OVER (PARTITION BY events.distinct_id ORDER BY toTimeZone(events.timestamp, %(hogql_val_1)s) ASC ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000"
            ),
        )

        # No rows but order by exists
        self.assertEqual(
            self._select(
                "SELECT distinct_id, lag(event) OVER (PARTITION BY distinct_id ORDER BY timestamp) FROM events"
            ),
            self._with_active_events_table(
                f"SELECT events.distinct_id AS distinct_id, lagInFrame(toNullable(events.event)) OVER (PARTITION BY events.distinct_id ORDER BY toTimeZone(events.timestamp, %(hogql_val_0)s) ASC ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000"
            ),
        )

    def test_window_functions_with_window(self):
        self.assertEqual(
            self._select(
                "SELECT distinct_id, min(timestamp) over win1 as timestamp FROM events WINDOW win1 as (PARTITION by distinct_id ORDER BY timestamp DESC ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)"
            ),
            self._with_active_events_table(
                f"SELECT events.distinct_id AS distinct_id, min(toTimeZone(events.timestamp, %(hogql_val_0)s)) OVER win1 AS timestamp FROM events WHERE equals(events.team_id, {self.team.pk}) WINDOW win1 AS (PARTITION BY events.distinct_id ORDER BY timestamp DESC ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_window_functions_with_arg(self):
        self.assertEqual(
            self._select(
                "SELECT quantiles(0.0, 0.25, 0.5, 0.75, 1.0)(distinct distinct_id) over () as values FROM events"
            ),
            self._with_active_events_table(
                f"SELECT quantiles(0.0, 0.25, 0.5, 0.75, 1.0)(events.distinct_id) OVER () AS values FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000"
            ),
        )

    def test_nullish_concat(self):
        self.assertEqual(
            self._expr("concat(null, 'a', 3, toString(4), toString(NULL))"),
            f"concat('', %(hogql_val_0)s, toString(3), toString(4), '')",
        )

    def test_concat_pipes(self):
        self.assertEqual(
            self._expr("'a' || 'b' || 3 || timestamp"),
            f"concat(%(hogql_val_0)s, %(hogql_val_1)s, toString(3), ifNull(toString(toTimeZone(events.timestamp, %(hogql_val_2)s)), ''))",
        )

    def test_to_start_of_week_gets_mode(self):
        # It's important we use ints and not WeekStartDay here, because it's the former that's actually in the DB
        default_week_context = HogQLContext(team_id=self.team.pk, database=Database(None, None))
        sunday_week_context = HogQLContext(team_id=self.team.pk, database=Database(None, WeekStartDay.SUNDAY))
        monday_week_context = HogQLContext(team_id=self.team.pk, database=Database(None, WeekStartDay.MONDAY))

        self.assertEqual(
            self._expr("toStartOfWeek(timestamp)", default_week_context),  # Sunday is the default
            f"toStartOfWeek(toTimeZone(events.timestamp, %(hogql_val_0)s), 0)",
        )
        self.assertEqual(
            self._expr("toStartOfWeek(timestamp)"),  # Sunday is the default
            f"toStartOfWeek(toTimeZone(events.timestamp, %(hogql_val_0)s), 0)",
        )
        self.assertEqual(
            self._expr("toStartOfWeek(timestamp)", sunday_week_context),
            f"toStartOfWeek(toTimeZone(events.timestamp, %(hogql_val_0)s), 0)",
        )
        self.assertEqual(
            self._expr("toStartOfWeek(timestamp)", monday_week_context),
            f"toStartOfWeek(toTimeZone(events.timestamp, %(hogql_val_0)s), 3)",
        )

    def test_functions_expecting_datetime_arg(self):
        self.assertEqual(
            self._expr("tumble(toDateTime('2023-06-12'), toIntervalDay('1')) as t"),
            f"tumble(assumeNotNull(toDateTime(toDateTime(%(hogql_val_0)s, %(hogql_val_1)s))), toIntervalDay(%(hogql_val_2)s)) AS t",
        )
        self.assertEqual(
            self._expr("tumble(now(), toIntervalDay('1')) as t"),
            f"tumble(toDateTime(now64(6, %(hogql_val_0)s), 'UTC'), toIntervalDay(%(hogql_val_1)s)) AS t",
        )
        self.assertEqual(
            self._expr("tumble(parseDateTime('2021-01-04+23:00:00', '%Y-%m-%d+%H:%i:%s'), toIntervalDay('1')) as t"),
            f"tumble(assumeNotNull(toDateTime(parseDateTimeOrNull(%(hogql_val_0)s, %(hogql_val_1)s, %(hogql_val_2)s))), toIntervalDay(%(hogql_val_3)s)) AS t",
        )
        self.assertEqual(
            self._expr("tumble(parseDateTimeBestEffort('23/10/2020 12:12:57'), toIntervalDay('1')) as t"),
            f"tumble(assumeNotNull(toDateTime(parseDateTime64BestEffort(%(hogql_val_0)s, 6, %(hogql_val_1)s))), toIntervalDay(%(hogql_val_2)s)) AS t",
        )
        self.assertEqual(
            self._select("SELECT tumble(timestamp, toIntervalDay('1')) as t FROM events"),
            self._with_active_events_table(
                f"SELECT tumble(toDateTime(toTimeZone(events.timestamp, %(hogql_val_0)s), 'UTC'), toIntervalDay(%(hogql_val_1)s)) AS t FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )

    def test_field_nullable_equals(self):
        generated_sql_statements1 = self._select(
            "SELECT "
            "start_time = toStartOfMonth(now()) as a, "
            "1 = 1 as b, "
            "click_count = 1 as c, "
            "1 = click_count as d, "
            "click_count = keypress_count as e, "
            "click_count = null as f, "
            "null = click_count as g "
            "FROM session_replay_events"
        )
        generated_sql_statements2 = self._select(
            "SELECT "
            "equals(start_time, toStartOfMonth(now())) as a, "
            "equals(1, 1) as b, "
            "equals(click_count, 1) as c, "
            "equals(1, click_count) as d, "
            "equals(click_count, keypress_count) as e, "
            "equals(click_count, null) as f, "
            "equals(null, click_count) as g "
            "FROM session_replay_events"
        )
        assert generated_sql_statements1 == generated_sql_statements2
        assert generated_sql_statements1 == (
            f"SELECT "
            # The view projects min(...)/sum(...), which resolve non-nullable, and the printer reads a subquery
            # column's nullability from its resolved type — so every comparison below prints bare, no ifNull wrapping.
            # start_time = toStartOfMonth(now())
            f"equals(session_replay_events.start_time, toStartOfMonth(now64(6, %(hogql_val_1)s))) AS a, "
            # 1 = 1
            f"1 AS b, "
            # click_count = 1
            f"equals(session_replay_events.click_count, 1) AS c, "
            # 1 = click_count
            f"equals(1, session_replay_events.click_count) AS d, "
            # click_count = keypress_count
            f"equals(session_replay_events.click_count, session_replay_events.keypress_count) AS e, "
            # click_count = null
            f"isNull(session_replay_events.click_count) AS f, "
            # null = click_count
            f"isNull(session_replay_events.click_count) AS g "
            # ...
            f"FROM (SELECT min(toTimeZone(session_replay_events.min_first_timestamp, %(hogql_val_0)s)) AS start_time, sum(session_replay_events.click_count) AS click_count, sum(session_replay_events.keypress_count) AS keypress_count FROM session_replay_events WHERE equals(session_replay_events.team_id, {self.team.pk})) AS session_replay_events LIMIT {MAX_SELECT_RETURNED_ROWS}"
        )

    def test_field_nullable_not_equals(self):
        generated_sql1 = self._select(
            "SELECT start_time != toStartOfMonth(now()) as a, 1 != 1 as b, "
            "click_count != 1 as c, 1 != click_count as d, click_count != keypress_count as e, click_count != null as f, null != click_count as g "
            "FROM session_replay_events"
        )
        generated_sql2 = self._select(
            "SELECT notEquals(start_time, toStartOfMonth(now())) as a, notEquals(1, 1) as b, "
            "notEquals(click_count, 1) as c, notEquals(1, click_count) as d, notEquals(click_count, keypress_count) as e, notEquals(click_count, null) as f, notEquals(null, click_count) as g "
            "FROM session_replay_events"
        )
        assert generated_sql1 == generated_sql2
        assert generated_sql1 == (
            f"SELECT "
            # Same as test_field_nullable_equals: non-nullable view columns print bare comparisons.
            # start_time != toStartOfMonth(now())
            f"notEquals(session_replay_events.start_time, toStartOfMonth(now64(6, %(hogql_val_1)s))) AS a, "
            # 1 != 1
            f"0 AS b, "
            # click_count != 1
            f"notEquals(session_replay_events.click_count, 1) AS c, "
            # 1 != click_count
            f"notEquals(1, session_replay_events.click_count) AS d, "
            # click_count != keypress_count
            f"notEquals(session_replay_events.click_count, session_replay_events.keypress_count) AS e, "
            # click_count != null
            f"isNotNull(session_replay_events.click_count) AS f, "
            # null != click_count
            f"isNotNull(session_replay_events.click_count) AS g "
            # ...
            f"FROM (SELECT min(toTimeZone(session_replay_events.min_first_timestamp, %(hogql_val_0)s)) AS start_time, sum(session_replay_events.click_count) AS click_count, sum(session_replay_events.keypress_count) AS keypress_count FROM session_replay_events WHERE equals(session_replay_events.team_id, {self.team.pk})) AS session_replay_events LIMIT {MAX_SELECT_RETURNED_ROWS}"
        )

    def test_subquery_column_nullability_drives_comparison_wrapping(self):
        # The printer reads a subquery column's nullability from its resolved type. Both directions matter: a
        # genuinely nullable projection must KEEP its ifNull comparison guard (erasing it would change NULL semantics
        # outside filter position), and a non-nullable projection prints bare (wrapping it hides the column from
        # join-key detection and skip indexes).
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=Database())
        context.database.get_table("events").fields["nullable_field"] = StringDatabaseField(  # type: ignore
            name="nullable_field", nullable=True
        )
        printed_nullable = self._select(
            "SELECT x = 'a' AS matches FROM (SELECT nullable_field AS x FROM events) AS sub",
            context,
        )
        assert "ifNull(equals(sub.x, %(hogql_val_0)s), 0) AS matches" in printed_nullable, printed_nullable

        printed_non_nullable = self._select(
            "SELECT x = 'a' AS matches FROM (SELECT event AS x FROM events) AS sub",
            HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=Database()),
        )
        assert "equals(sub.x, %(hogql_val_0)s) AS matches" in printed_non_nullable, printed_non_nullable
        assert "ifNull" not in printed_non_nullable.split("FROM")[0], printed_non_nullable

    def test_field_nullable_not_in(self):
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=Database())
        context.database.get_table("events").fields["nullable_field"] = StringDatabaseField(  # type: ignore
            name="nullable_field", nullable=True
        )

        generated_sql = self._select(
            "SELECT minIf(timestamp, nullable_field NOT IN ('a', 'b')) AS first_seen FROM events",
            context,
        )

        assert generated_sql == self._with_active_events_table(
            "SELECT "
            "minIf(toTimeZone(events.timestamp, %(hogql_val_0)s), "
            "ifNull(notIn(events.nullable_field, tuple(%(hogql_val_1)s, %(hogql_val_2)s)), 1)) AS first_seen "
            f"FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
        )

    def test_typed_string_function_prevents_ifnull_wrapping_in_comparison(self):
        sql = self._expr("event = base64Encode('test')")

        self.assertNotIn("ifNull(", sql)
        self.assertTrue(sql.startswith("equals("))

    def test_typed_url_function_prevents_ifnull_wrapping_in_comparison(self):
        sql = self._expr("event = protocol('https://posthog.com')")

        self.assertNotIn("ifNull(", sql)
        self.assertTrue(sql.startswith("equals("))

    def test_assume_not_null_prevents_ifnull_wrapping_for_unknown_function(self):
        sql_without = self._expr("event = throwIf(0, 'not reached')")
        self.assertIn("ifNull(", sql_without)

        sql_with = self._expr("event = assumeNotNull(throwIf(0, 'not reached'))")
        self.assertNotIn("ifNull(", sql_with)
        self.assertTrue(sql_with.startswith("equals("))

    def test_typed_string_function_prevents_ifnull_wrapping_not_equals(self):
        sql = self._expr("event != base64Encode('test')")

        self.assertNotIn("ifNull(", sql)
        self.assertTrue(sql.startswith("notEquals("))

    def test_typed_url_function_prevents_ifnull_wrapping_not_equals(self):
        sql = self._expr("event != protocol('https://posthog.com')")

        self.assertNotIn("ifNull(", sql)
        self.assertTrue(sql.startswith("notEquals("))

    def test_assume_not_null_prevents_ifnull_wrapping_unknown_function_not_equals(self):
        sql_without = self._expr("event != throwIf(0, 'not reached')")
        self.assertIn("ifNull(", sql_without)

        sql_with = self._expr("event != assumeNotNull(throwIf(0, 'not reached'))")
        self.assertNotIn("ifNull(", sql_with)
        self.assertTrue(sql_with.startswith("notEquals("))

    def test_field_nullable_boolean(self):
        PropertyDefinition.objects.create(
            team=self.team, name="is_boolean", property_type="Boolean", type=PropertyDefinition.Type.EVENT
        )
        try:
            from ee.clickhouse.materialized_columns.analyze import materialize
        except ModuleNotFoundError:
            # EE not available? Assume we're good
            self.assertEqual(1 + 2, 3)
            return
        materialize("events", "is_boolean")
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        generated_sql_statements1 = self._select(
            "SELECT "
            "properties.is_boolean = true,"
            "properties.is_boolean = false, "
            "properties.is_boolean is null "
            "FROM events",
            context=context,
        )
        property_expr = (
            "events.properties.is_boolean"
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "nullIf(nullIf(events.mat_is_boolean, ''), 'null')"
        )
        assert generated_sql_statements1 == self._with_active_events_table(
            f"SELECT "
            f"ifNull(equals(accurateCastOrNull(transform(toString({property_expr}), %(hogql_val_0)s, %(hogql_val_1)s, NULL), %(hogql_val_2)s), 1), 0), "
            f"ifNull(equals(accurateCastOrNull(transform(toString({property_expr}), %(hogql_val_3)s, %(hogql_val_4)s, NULL), %(hogql_val_5)s), 0), 0), "
            f"isNull(accurateCastOrNull(transform(toString({property_expr}), %(hogql_val_6)s, %(hogql_val_7)s, NULL), %(hogql_val_8)s)) "
            f"FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
        )
        assert context.values == {
            "hogql_val_0": ["true", "false"],
            "hogql_val_1": [1, 0],
            "hogql_val_2": "Bool",
            "hogql_val_3": ["true", "false"],
            "hogql_val_4": [1, 0],
            "hogql_val_5": "Bool",
            "hogql_val_6": ["true", "false"],
            "hogql_val_7": [1, 0],
            "hogql_val_8": "Bool",
        }

    @patch("posthog.clickhouse.materialized_columns.get_enabled_materialized_columns_by_table")
    def test_ai_trace_id_optimizations(self, mock_matcols_by_table):
        """Test that $ai_trace_id uses the active storage path without wrappers that block skip indexes."""
        from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails

        # The column is in the registry either way; JSON-backed event properties must ignore it.
        mat_col = MaterializedColumn(
            name="mat_$ai_trace_id",
            details=MaterializedColumnDetails(
                table_column="properties", property_name="$ai_trace_id", is_disabled=False
            ),
            is_nullable=True,
        )
        mock_matcols_by_table.return_value = {"events": {("$ai_trace_id", "properties"): mat_col}}

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            expected_expr = "CAST(events.properties.`$ai_trace_id`, 'Nullable(String)')"
        else:
            expected_expr = "events.`mat_$ai_trace_id`"
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)

        sql = self._select("SELECT * FROM events WHERE properties.$ai_trace_id = 'trace123'", context)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertNotIn("mat_$ai_trace_id", sql)

        # Find the placeholder that holds our value (index varies with number of joins)
        trace_param_key = next((k for k, v in context.values.items() if v == "trace123"), None)
        self.assertIsNotNone(trace_param_key, "Expected 'trace123' to be recorded as a parameter value")
        self.assertIn(f"equals({expected_expr}, %({trace_param_key})s)", sql)
        self.assertIn("WHERE and(equals(events.team_id,", sql)

        # The read itself already maps an empty value to NULL, so no outer nullIf wraps it.
        context = HogQLContext(team_id=self.team.pk)
        sql = self._expr("properties.$ai_trace_id", context)

        self.assertEqual(
            sql.strip(),
            self._json_dynamic_property_expr("$ai_trace_id")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else expected_expr,
        )

        # IN operations - no ifNull wrapping
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        sql = self._select("SELECT * FROM events WHERE properties.$ai_trace_id IN ('trace1', 'trace2')", context)

        # Should generate clean IN without ifNull wrapper
        trace1_param_key = next((k for k, v in context.values.items() if v == "trace1"), None)
        assert trace1_param_key is not None, "Expected 'trace1' to be recorded as a parameter value"
        trace2_param_key = next((k for k, v in context.values.items() if v == "trace2"), None)
        assert trace2_param_key is not None, "Expected 'trace2' to be recorded as a parameter value"
        expected_in = f"in({expected_expr}, tuple(%({trace1_param_key})s, %({trace2_param_key})s))"
        self.assertIn(expected_in, sql)
        self.assertNotIn("ifNull(in", sql)

        # NOT IN operations - no ifNull wrapping
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        sql = self._select("SELECT * FROM events WHERE properties.$ai_trace_id NOT IN ('trace1', 'trace2')", context)

        trace1_param_key = next((k for k, v in context.values.items() if v == "trace1"), None)
        assert trace1_param_key is not None, "Expected 'trace1' to be recorded as a parameter value"
        trace2_param_key = next((k for k, v in context.values.items() if v == "trace2"), None)
        assert trace2_param_key is not None, "Expected 'trace2' to be recorded as a parameter value"
        self.assertIn(f"notIn({expected_expr}, tuple(%({trace1_param_key})s, %({trace2_param_key})s))", sql)
        self.assertNotIn("ifNull(notIn", sql)

        # IS [NOT] NULL must print a null check, because equals(x, NULL) is always NULL in ClickHouse
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        sql = self._select(
            "SELECT countIf(properties.$ai_trace_id IS NOT NULL), countIf(properties.$ai_trace_id IS NULL) "
            "FROM events WHERE properties.$ai_trace_id IS NOT NULL",
            context,
        )
        read_expr = (
            "events.properties.`$ai_trace_id`" if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else expected_expr
        )
        self.assertIn(f"countIf(isNotNull({read_expr}))", sql)
        self.assertIn(f"countIf(isNull({read_expr}))", sql)
        self.assertIn(f"isNotNull({read_expr})) LIMIT", sql)

        # Dynamic properties use JSON subcolumns under the new schema and JSON extraction under legacy.
        # `other_prop` is not in the materialized-column registry, so it stays on the JSON path.
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)

        sql = self._select("SELECT * FROM events WHERE properties.other_prop = 'value'", context)

        value_param_key = next((k for k, v in context.values.items() if v == "value"), None)
        assert value_param_key is not None, "Expected 'value' to be recorded as a parameter value"
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            other_prop_expr = "CAST(events.properties.other_prop, 'Nullable(String)')"
            self.assertIn(f"ifNull(equals({other_prop_expr}, %({value_param_key})s), 0)", sql)
            self.assertNotIn("JSONExtractRaw(events.properties,", sql)
        else:
            other_prop_param_key = next((k for k, v in context.values.items() if v == "other_prop"), None)
            assert other_prop_param_key is not None, "Expected 'other_prop' to be recorded as a parameter value"
            self.assertIn(
                f"ifNull(equals(replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %({other_prop_param_key})s), ''), 'null'), '^\"|\"$', ''), %({value_param_key})s), 0)",
                sql,
            )

    @patch("posthog.clickhouse.materialized_columns.get_enabled_materialized_columns_by_table")
    def test_ai_session_id_optimizations(self, mock_matcols_by_table):
        """Test that $ai_session_id uses the active storage path without wrappers that block skip indexes."""
        from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails

        # The column is in the registry either way; JSON-backed event properties must ignore it.
        mat_col = MaterializedColumn(
            name="mat_$ai_session_id",
            details=MaterializedColumnDetails(
                table_column="properties", property_name="$ai_session_id", is_disabled=False
            ),
            is_nullable=True,
        )
        mock_matcols_by_table.return_value = {"events": {("$ai_session_id", "properties"): mat_col}}

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            expected_expr = "CAST(events.properties.`$ai_session_id`, 'Nullable(String)')"
        else:
            expected_expr = "events.`mat_$ai_session_id`"
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)

        sql = self._select("SELECT * FROM events WHERE properties.$ai_session_id = 'session123'", context)

        session_param_key = next((k for k, v in context.values.items() if v == "session123"), None)
        assert session_param_key is not None, "Expected 'session123' to be recorded as a parameter value"
        self.assertIn(f"equals({expected_expr}, %({session_param_key})s)", sql)
        self.assertIn("WHERE and(equals(events.team_id,", sql)

        # The read itself already maps an empty value to NULL, so no outer nullIf wraps it.
        context = HogQLContext(team_id=self.team.pk)
        sql = self._expr("properties.$ai_session_id", context)

        self.assertEqual(
            sql.strip(),
            self._json_dynamic_property_expr("$ai_session_id")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else expected_expr,
        )

        # IN operations - no ifNull wrapping
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        sql = self._select("SELECT * FROM events WHERE properties.$ai_session_id IN ('session1', 'session2')", context)

        # Should generate clean IN without ifNull wrapper
        session1_param_key = next((k for k, v in context.values.items() if v == "session1"), None)
        assert session1_param_key is not None, "Expected 'session1' to be recorded as a parameter value"
        session2_param_key = next((k for k, v in context.values.items() if v == "session2"), None)
        assert session2_param_key is not None, "Expected 'session2' to be recorded as a parameter value"
        expected_in = f"in({expected_expr}, tuple(%({session1_param_key})s, %({session2_param_key})s))"
        self.assertIn(expected_in, sql)
        self.assertNotIn("ifNull(in", sql)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertNotIn("mat_$ai_session_id", sql)

    @patch("posthog.clickhouse.materialized_columns.get_enabled_materialized_columns_by_table")
    def test_materialized_property_through_column_aliased_table(self, mock_matcols_by_table):
        # A property read through a column-renamed table (`FROM events AS e (...)`, a ColumnAliasedTableType) must still
        # resolve to the active storage path. Property resolution has to unwrap that table type to reach the real table; if
        # it doesn't, the read silently falls back to a slow JSONExtract over the raw blob.
        from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails

        # The column is in the registry either way; JSON-backed event properties must ignore it.
        mat_col = MaterializedColumn(
            name="mat_foo",
            details=MaterializedColumnDetails(table_column="properties", property_name="foo", is_disabled=False),
            is_nullable=False,
        )
        mock_matcols_by_table.return_value = {"events": {("foo", "properties"): mat_col}}
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        sql = self._select("SELECT e.properties.foo FROM events AS e (a, b)", context)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertIn(self._json_dynamic_property_expr("foo", "e"), sql)
            self.assertIn("FROM events_json AS e", sql)
            self.assertNotIn("mat_foo", sql)
        else:
            self.assertIn("mat_foo", sql)
        self.assertNotIn("JSONExtractRaw(events.properties", sql)

    @patch("posthog.clickhouse.materialized_columns.get_enabled_materialized_columns_by_table")
    def test_deep_key_materialized_read_prints_shared_json_extract_shape(self, mock_matcols_by_table):
        # Legacy materialized columns store the first key as a raw JSON string, so deeper reads must extract the tail
        # keys with the same SQL shape as ingest and backfill. The native table stores an object as a string of its
        # JSON text, so it extracts the tail keys from the first key's text the same way.
        from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails

        # The column is in the registry either way; JSON-backed event properties must ignore it.
        mat_col = MaterializedColumn(
            name="mat_foo",
            details=MaterializedColumnDetails(table_column="properties", property_name="foo", is_disabled=False),
            is_nullable=False,
        )
        mock_matcols_by_table.return_value = {"events": {("foo", "properties"): mat_col}}

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            expected = self._json_dynamic_subcolumn_path_expr("events.properties", ["foo", "bar"])
            expected_values = {"hogql_val_0": "bar"}
        else:
            head = "nullIf(nullIf(events.mat_foo, ''), 'null')"
            expected = json_extract_trim_quotes(head, "%(hogql_val_0)s")
            expected_values = {"hogql_val_0": "bar"}
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        printed = self._expr("properties.foo.bar", context)
        self.assertEqual(printed, expected)
        self.assertEqual(context.values, expected_values)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertNotIn("mat_foo", printed)

    def _print_constant(self, node: ast.Constant) -> str:
        return print_prepared_ast(
            node, HogQLContext(team_id=self.team.pk, enable_select_queries=True), "clickhouse", stack=[]
        )

    def test_inline_sentinel_renders_allowlisted_literal_inline(self):
        # An allowlisted scrubbing sentinel renders inline (escaped), not as a bound parameter.
        self.assertEqual(self._print_constant(ast.Constant(value="null", inline_sentinel=True)), "'null'")

    def test_inline_sentinel_rejects_non_allowlisted_literal(self):
        # The flag is internal-only; setting it on anything outside the sentinel allowlist is a bug, so the printer
        # refuses to inline it rather than emit unparameterized text.
        with self.assertRaises(ImpossibleASTError):
            self._print_constant(ast.Constant(value="evil'; DROP", inline_sentinel=True))

    def test_field_nullable_like(self):
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=Database())
        context.database.get_table("events").fields["nullable_field"] = StringDatabaseField(  # type: ignore
            name="nullable_field", nullable=True
        )
        generated_sql_statements1 = self._select(
            "SELECT "
            "nullable_field like 'a' as a, "
            "nullable_field like null as b, "
            "null like nullable_field as c, "
            "null like 'a' as d, "
            "'a' like nullable_field as e, "
            "'a' like null as f "
            "FROM events",
            context,
        )

        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=Database())
        context.database.get_table("events").fields["nullable_field"] = StringDatabaseField(  # type: ignore
            name="nullable_field", nullable=True
        )
        generated_sql_statements2 = self._select(
            "SELECT "
            "like(nullable_field, 'a') as a, "
            "like(nullable_field, null) as b, "
            "like(null, nullable_field) as c, "
            "like(null, 'a') as d, "
            "like('a', nullable_field) as e, "
            "like('a', null) as f "
            "FROM events",
            context,
        )
        assert generated_sql_statements1 == generated_sql_statements2
        assert generated_sql_statements1 == self._with_active_events_table(
            f"SELECT "
            # event like 'a',
            "ifNull(like(events.nullable_field, %(hogql_val_0)s), 0) AS a, "
            # event like null,
            "isNull(events.nullable_field) AS b, "
            # null like event,
            "isNull(events.nullable_field) AS c, "
            # null like 'a',
            "ifNull(like(NULL, %(hogql_val_1)s), 0) AS d, "
            # 'a' like event,
            "ifNull(like(%(hogql_val_2)s, events.nullable_field), 0) AS e, "
            # 'a' like null
            "isNull(%(hogql_val_3)s) AS f "
            f"FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
        )

    def test_field_nullable_not_like(self):
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=Database())
        context.database.get_table("events").fields["nullable_field"] = StringDatabaseField(  # type: ignore
            name="nullable_field", nullable=True
        )
        generated_sql_statements1 = self._select(
            "SELECT "
            "nullable_field not like 'a' as a, "
            "nullable_field not like null as b, "
            "null not like nullable_field as c, "
            "null not like 'a' as d, "
            "'a' not like nullable_field as e, "
            "'a' not like null as f "
            "FROM events",
            context,
        )

        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=Database())
        context.database.get_table("events").fields["nullable_field"] = StringDatabaseField(  # type: ignore
            name="nullable_field", nullable=True
        )
        generated_sql_statements2 = self._select(
            "SELECT "
            "notLike(nullable_field, 'a') as a, "
            "notLike(nullable_field, null) as b, "
            "notLike(null, nullable_field) as c, "
            "notLike(null, 'a') as d, "
            "notLike('a', nullable_field) as e, "
            "notLike('a', null) as f "
            "FROM events",
            context,
        )
        assert generated_sql_statements1 == generated_sql_statements2
        assert generated_sql_statements1 == self._with_active_events_table(
            f"SELECT "
            # event like 'a',
            "ifNull(notLike(events.nullable_field, %(hogql_val_0)s), 1) AS a, "
            # event like null,
            "isNotNull(events.nullable_field) AS b, "
            # null like event,
            "isNotNull(events.nullable_field) AS c, "
            # null like 'a',
            "ifNull(notLike(NULL, %(hogql_val_1)s), 1) AS d, "
            # 'a' like event,
            "ifNull(notLike(%(hogql_val_2)s, events.nullable_field), 1) AS e, "
            # 'a' like null
            "isNotNull(%(hogql_val_3)s) AS f "
            f"FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
        )

    def test_print_global_settings(self):
        printed = self._print("SELECT 1 FROM events", settings=HogQLGlobalSettings(max_execution_time=10))
        self.assertEqual(
            printed,
            self._with_active_events_table(
                f"SELECT 1 FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS} SETTINGS readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            ),
        )

    def test_log_entries_queries_inherit_profile_spill(self):
        printed = self._print(
            "SELECT instance_id, max(timestamp) FROM log_entries GROUP BY instance_id",
            settings=HogQLGlobalSettings(),
        )
        assert "max_bytes_before_external_group_by" not in printed, printed

    def test_log_entries_subquery_inherits_profile_spill(self):
        printed = self._print(
            "SELECT session_id FROM session_replay_events WHERE session_id IN (SELECT log_source_id FROM console_logs_log_entries)",
            settings=HogQLGlobalSettings(),
        )
        assert "max_bytes_before_external_group_by" not in printed, printed

    def test_non_log_entries_queries_keep_spill_disabled(self):
        printed = self._print("SELECT event FROM events", settings=HogQLGlobalSettings())
        assert "max_bytes_before_external_group_by=0" in printed, printed

    def test_log_entries_keeps_explicit_spill_threshold(self):
        printed = self._print(
            "SELECT message FROM log_entries",
            settings=HogQLGlobalSettings(max_bytes_before_external_group_by=1_000_000),
        )
        assert "max_bytes_before_external_group_by=1000000" in printed, printed

    def test_log_entries_keeps_explicit_zero_spill_threshold(self):
        printed = self._print(
            "SELECT message FROM log_entries",
            settings=HogQLGlobalSettings(max_bytes_before_external_group_by=0),
        )
        assert "max_bytes_before_external_group_by=0" in printed, printed

    def test_print_query_level_settings(self):
        query = parse_select("SELECT 1 FROM events")
        assert isinstance(query, ast.SelectQuery)
        query.settings = HogQLQuerySettings(optimize_aggregation_in_order=True)
        printed, _ = prepare_and_print_ast(
            query,
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "clickhouse",
        )
        self.assertEqual(
            printed,
            self._with_active_events_table(
                f"SELECT 1 FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS} SETTINGS optimize_aggregation_in_order=1"
            ),
        )

    def test_print_both_settings(self):
        query = parse_select("SELECT 1 FROM events")
        assert isinstance(query, ast.SelectQuery)
        query.settings = HogQLQuerySettings(optimize_aggregation_in_order=True)
        printed, _ = prepare_and_print_ast(
            query,
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "clickhouse",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        self.assertEqual(
            printed,
            self._with_active_events_table(
                f"SELECT 1 FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS} SETTINGS optimize_aggregation_in_order=1, readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            ),
        )

    def test_table_top_level_settings_added_to_query(self):
        printed = self._print("SELECT job_id FROM preaggregation_results")
        assert "load_balancing='in_order'" in printed

    def test_table_top_level_settings_not_added_for_regular_tables(self):
        printed = self._print("SELECT event FROM events")
        assert "load_balancing" not in printed

    def test_table_top_level_settings_deduplication(self):
        printed = self._print(
            "SELECT a.job_id, b.job_id "
            "FROM preaggregation_results a "
            "JOIN experiment_exposures_preaggregated b ON a.job_id = b.job_id"
        )
        assert printed.count("load_balancing") == 1

    def test_table_top_level_settings_conflict_between_tables(self):
        db = Database()
        db.get_table("preaggregation_results").top_level_settings = HogQLQuerySettings(load_balancing="round_robin")
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=db)
        query_both = parse_select(
            "SELECT a.job_id, b.job_id "
            "FROM preaggregation_results a "
            "JOIN experiment_exposures_preaggregated b ON a.job_id = b.job_id"
        )
        with self.assertRaises(QueryError) as cm:
            prepare_and_print_ast(query_both, context, "clickhouse")
        assert "Conflicting" in str(cm.exception)

    def test_table_top_level_settings_conflict_with_query_settings(self):
        query = parse_select("SELECT job_id FROM preaggregation_results")
        assert isinstance(query, ast.SelectQuery)
        query.settings = HogQLQuerySettings(load_balancing="round_robin")
        with self.assertRaises(QueryError) as cm:
            prepare_and_print_ast(
                query,
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                "clickhouse",
            )
        assert "Conflicting" in str(cm.exception)

    def test_table_top_level_settings_conflict_with_global_settings(self):
        query = parse_select("SELECT job_id FROM preaggregation_results")
        with self.assertRaises(QueryError) as cm:
            prepare_and_print_ast(
                query,
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                "clickhouse",
                settings=HogQLGlobalSettings(load_balancing="round_robin"),
            )
        assert "Conflicting" in str(cm.exception)

    def test_table_top_level_settings_same_value_in_query_settings(self):
        query = parse_select("SELECT job_id FROM preaggregation_results")
        assert isinstance(query, ast.SelectQuery)
        query.settings = HogQLQuerySettings(load_balancing="in_order")
        printed, _ = prepare_and_print_ast(
            query,
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "clickhouse",
        )
        assert "load_balancing='in_order'" in printed
        assert printed.count("load_balancing") == 1

    def test_table_top_level_settings_with_global_settings_single_clause(self):
        query = parse_select("SELECT job_id FROM preaggregation_results")
        printed, _ = prepare_and_print_ast(
            query,
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "clickhouse",
            settings=HogQLGlobalSettings(max_execution_time=30),
        )
        assert "load_balancing='in_order'" in printed
        assert printed.count("SETTINGS") == 1
        assert printed.count("load_balancing") == 1

    def test_subquery_table_settings_bubble_up(self):
        printed = self._print("SELECT job_id FROM (SELECT job_id FROM preaggregation_results)")
        assert "load_balancing='in_order'" in printed

    def test_warehouse_csv_table_with_double_quotes_setting(self):
        from posthog.hogql.database.models import TableNode
        from posthog.hogql.database.s3_table import DataWarehouseTable as HogQLDataWarehouseTable

        csv_table = HogQLDataWarehouseTable(
            name="csv_table",
            url="https://example.com/test.csv",
            format="CSVWithNames",
            fields={"col1": StringDatabaseField(name="col1")},
            structure="`col1` String",
            top_level_settings=HogQLQuerySettings(format_csv_allow_double_quotes=True),
        )
        db = Database()
        root = TableNode()
        root.add_child(TableNode(name="csv_table", table=csv_table))
        db._add_warehouse_tables(root)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=db)
        query = parse_select("SELECT col1 FROM csv_table")
        printed, _ = prepare_and_print_ast(query, context, "clickhouse")
        assert "format_csv_allow_double_quotes=1" in printed

    @parameterized.expand(["Parquet", "Delta", "DeltaS3Wrapper"])
    def test_warehouse_parquet_table_disables_prewhere_scoped(self, fmt: str):
        from posthog.hogql.database.models import TableNode
        from posthog.hogql.database.s3_table import DataWarehouseTable as HogQLDataWarehouseTable

        parquet_table = HogQLDataWarehouseTable(
            name="parquet_table",
            url="https://example.com/test.parquet",
            format=fmt,
            fields={"col1": StringDatabaseField(name="col1")},
            structure="`col1` String",
        )
        db = Database()
        root = TableNode()
        root.add_child(TableNode(name="parquet_table", table=parquet_table))
        db._add_warehouse_tables(root)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=db)
        query = parse_select("SELECT col1 FROM parquet_table")
        printed, _ = prepare_and_print_ast(query, context, "clickhouse")
        # PREWHERE is disabled only inside the subquery wrapping the read, so the
        # surrounding query keeps PREWHERE. The read renders as s3() for Parquet/
        # DeltaS3Wrapper and deltaLake() for Delta, so assert on the wrap, not the function.
        assert "(SELECT * FROM " in printed
        assert "SETTINGS optimize_move_to_prewhere = 0)" in printed
        assert printed.count("optimize_move_to_prewhere") == 1

    def test_pretty_print(self):
        printed = self._pretty("SELECT 1, event FROM events")
        self.assertEqual(
            printed,
            f"SELECT\n    1,\n    event\nFROM\n    events\nLIMIT {MAX_SELECT_RETURNED_ROWS}",
        )

    def test_pretty_print_subquery(self):
        printed = self._pretty("SELECT 1, event FROM (select 1, event from events)")
        self.assertEqual(
            printed,
            f"""SELECT\n    1,\n    event\nFROM\n    (SELECT\n        1,\n        event\n    FROM\n        events)\nLIMIT {MAX_SELECT_RETURNED_ROWS}""",
        )

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_large_pretty_print(self):
        printed = self._pretty(
            f"""
            SELECT
                groupArray(start_of_period) AS date,
                groupArray(counts) AS total,
                status
            FROM
                (SELECT
                    if(equals(status, 'dormant'), negate(sum(counts)), negate(negate(sum(counts)))) AS counts,
                    start_of_period,
                    status
                FROM
                    (SELECT
                        periods.start_of_period AS start_of_period,
                        0 AS counts,
                        status
                    FROM
                        (SELECT
                            minus(dateTrunc('day', assumeNotNull(toDateTime('2023-10-19 23:59:59'))), toIntervalDay(number)) AS start_of_period
                        FROM
                            numbers(dateDiff('day', dateTrunc('day', assumeNotNull(toDateTime('2023-09-19 00:00:00'))), dateTrunc('day', plus(assumeNotNull(toDateTime('2023-10-19 23:59:59')), toIntervalDay(1))))) AS numbers) AS periods CROSS JOIN (SELECT
                            status
                        FROM
                            (SELECT
                                1)
                        ARRAY JOIN ['new', 'returning', 'resurrecting', 'dormant'] AS status) AS sec
                    ORDER BY
                        status ASC,
                        start_of_period ASC
                    UNION ALL
                    SELECT
                        start_of_period,
                        count(DISTINCT person_id) AS counts,
                        status
                    FROM
                        (SELECT
                            events.person.id AS person_id,
                            min(events.person.created_at) AS created_at,
                            arraySort(groupUniqArray(dateTrunc('day', events.timestamp))) AS all_activity,
                            arrayPopBack(arrayPushFront(all_activity, dateTrunc('day', created_at))) AS previous_activity,
                            arrayPopFront(arrayPushBack(all_activity, dateTrunc('day', toDateTime('1970-01-01 00:00:00')))) AS following_activity,
                            arrayMap((previous, current, index) -> if(equals(previous, current), 'new', if(and(equals(minus(current, toIntervalDay(1)), previous), notEquals(index, 1)), 'returning', 'resurrecting')), previous_activity, all_activity, arrayEnumerate(all_activity)) AS initial_status,
                            arrayMap((current, next) -> if(equals(plus(current, toIntervalDay(1)), next), '', 'dormant'), all_activity, following_activity) AS dormant_status,
                            arrayMap(x -> plus(x, toIntervalDay(1)), arrayFilter((current, is_dormant) -> equals(is_dormant, 'dormant'), all_activity, dormant_status)) AS dormant_periods,
                            arrayMap(x -> 'dormant', dormant_periods) AS dormant_label,
                            arrayConcat(arrayZip(all_activity, initial_status), arrayZip(dormant_periods, dormant_label)) AS temp_concat,
                            arrayJoin(temp_concat) AS period_status_pairs,
                            period_status_pairs.1 AS start_of_period,
                            period_status_pairs.2 AS status
                        FROM
                            events
                        WHERE
                            and(greaterOrEquals(timestamp, minus(dateTrunc('day', assumeNotNull(toDateTime('2023-09-19 00:00:00'))), toIntervalDay(1))), less(timestamp, plus(dateTrunc('day', assumeNotNull(toDateTime('2023-10-19 23:59:59'))), toIntervalDay(1))), equals(event, '$pageview'))
                        GROUP BY
                            person_id)
                    GROUP BY
                        start_of_period,
                        status)
                WHERE
                    and(lessOrEquals(start_of_period, dateTrunc('day', assumeNotNull(toDateTime('2023-10-19 23:59:59')))), greaterOrEquals(start_of_period, dateTrunc('day', assumeNotNull(toDateTime('2023-09-19 00:00:00')))))
                GROUP BY
                    start_of_period,
                    status
                ORDER BY
                    start_of_period ASC)
            GROUP BY
                status
            LIMIT {MAX_SELECT_RETURNED_ROWS}
        """
        )
        assert printed == self._schema_snapshot()

    def test_print_hidden_aliases_timestamp(self):
        printed = self._print(
            "select * from (SELECT timestamp, timestamp FROM events)",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        self.assertEqual(
            printed,
            self._with_active_events_table(
                f"SELECT timestamp AS timestamp FROM (SELECT toTimeZone(events.timestamp, %(hogql_val_0)s), "
                f"toTimeZone(events.timestamp, %(hogql_val_1)s) AS timestamp FROM events WHERE equals(events.team_id, {self.team.pk})) "
                f"LIMIT {MAX_SELECT_RETURNED_ROWS} SETTINGS readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            ),
        )

    def test_print_hidden_aliases_column_override(self):
        printed = self._print(
            "select * from (SELECT timestamp as event, event FROM events)",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        self.assertEqual(
            printed,
            self._with_active_events_table(
                f"SELECT event AS event FROM (SELECT toTimeZone(events.timestamp, %(hogql_val_0)s) AS event, "
                f"event FROM events WHERE equals(events.team_id, {self.team.pk})) "
                f"LIMIT {MAX_SELECT_RETURNED_ROWS} SETTINGS readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            ),
        )

    def test_print_hidden_aliases_properties(self):
        try:
            from ee.clickhouse.materialized_columns.analyze import materialize
        except ModuleNotFoundError:
            # EE not available? Assume we're good
            self.assertEqual(1 + 2, 3)
            return
        materialize("events", "$browser")

        printed = self._print(
            "select * from (SELECT properties.$browser FROM events)",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        browser_expr = (
            self._json_dynamic_property_expr("$browser")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "nullIf(nullIf(events.`mat_$browser`, ''), 'null')"
        )
        self.assertEqual(
            printed,
            self._with_active_events_table(
                f"SELECT `$browser` AS `$browser` FROM (SELECT {browser_expr} AS `$browser` "
                f"FROM events WHERE equals(events.team_id, {self.team.pk})) LIMIT {MAX_SELECT_RETURNED_ROWS} "
                f"SETTINGS readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            ),
        )
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertNotIn("mat_$browser", printed)

    def test_print_hidden_aliases_double_property(self):
        try:
            from ee.clickhouse.materialized_columns.analyze import materialize
        except ModuleNotFoundError:
            # EE not available? Assume we're good
            self.assertEqual(1 + 2, 3)
            return
        materialize("events", "$browser")

        printed = self._print(
            "select * from (SELECT properties.$browser, properties.$browser FROM events)",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        browser_expr = (
            self._json_dynamic_property_expr("$browser")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            else "nullIf(nullIf(events.`mat_$browser`, ''), 'null')"
        )
        self.assertEqual(
            printed,
            self._with_active_events_table(
                f"SELECT `$browser` AS `$browser` FROM (SELECT {browser_expr} AS `$browser`, "
                f"{browser_expr} AS `$browser` "
                f"FROM events WHERE equals(events.team_id, {self.team.pk})) LIMIT {MAX_SELECT_RETURNED_ROWS} "
                f"SETTINGS readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            ),
        )
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertNotIn("mat_$browser", printed)

    def test_lookup_domain_type(self):
        printed = self._print(
            "select lookupDomainType('www.google.com') as domain from events",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert (
            self._with_active_events_table(
                f"SELECT coalesce(dictGetOrNull('{CLICKHOUSE_DATABASE}.channel_definition_dict', 'domain_type', "
                "(coalesce(%(hogql_val_0)s, ''), 'source')), "
                f"dictGetOrNull('{CLICKHOUSE_DATABASE}.channel_definition_dict', 'domain_type', "
                "(cutToFirstSignificantSubdomain(coalesce(%(hogql_val_0)s, '')), 'source'))) AS domain "
                f"FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000 SETTINGS "
                "readonly=2, max_execution_time=10, allow_experimental_object_type=1, "
                "max_ast_elements=4000000, "
                f"max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            )
            == printed
        )

    def test_lookup_paid_source_type(self):
        printed = self._print(
            "select lookupPaidSourceType('google') as source from events",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert (
            self._with_active_events_table(
                f"SELECT if(isNull(%(hogql_val_0)s), NULL, coalesce(dictGetOrNull('{CLICKHOUSE_DATABASE}.channel_definition_dict', 'type_if_paid', "
                "(coalesce(%(hogql_val_0)s, ''), 'source')), "
                f"dictGetOrNull('{CLICKHOUSE_DATABASE}.channel_definition_dict', 'type_if_paid', "
                "(cutToFirstSignificantSubdomain(coalesce(%(hogql_val_0)s, '')), 'source')))) AS source "
                f"FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000 SETTINGS "
                "readonly=2, max_execution_time=10, allow_experimental_object_type=1, "
                "max_ast_elements=4000000, "
                f"max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            )
            == printed
        )

    def test_lookup_paid_medium_type(self):
        printed = self._print(
            "select lookupPaidMediumType('social') as medium from events",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert (
            self._with_active_events_table(
                f"SELECT if(isNull(%(hogql_val_0)s), NULL, dictGetOrNull('{CLICKHOUSE_DATABASE}.channel_definition_dict', 'type_if_paid', "
                "(coalesce(%(hogql_val_0)s, ''), 'medium'))) AS medium "
                f"FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS} SETTINGS "
                f"readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            )
            == printed
        )

    def test_lookup_organic_source_type(self):
        printed = self._print(
            "select lookupOrganicSourceType('google') as source  from events",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert (
            self._with_active_events_table(
                f"SELECT if(isNull(%(hogql_val_0)s), NULL, coalesce(dictGetOrNull('{CLICKHOUSE_DATABASE}.channel_definition_dict', 'type_if_organic', "
                "(coalesce(%(hogql_val_0)s, ''), 'source')), "
                f"dictGetOrNull('{CLICKHOUSE_DATABASE}.channel_definition_dict', 'type_if_organic', "
                "(cutToFirstSignificantSubdomain(coalesce(%(hogql_val_0)s, '')), 'source')))) AS source "
                f"FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000 SETTINGS "
                "readonly=2, max_execution_time=10, allow_experimental_object_type=1, "
                "max_ast_elements=4000000, "
                f"max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            )
            == printed
        )

    def test_lookup_organic_medium_type(self):
        printed = self._print(
            "select lookupOrganicMediumType('social') as medium from events",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert (
            self._with_active_events_table(
                f"SELECT if(isNull(%(hogql_val_0)s), NULL, dictGetOrNull('{CLICKHOUSE_DATABASE}.channel_definition_dict', 'type_if_organic', "
                "(coalesce(%(hogql_val_0)s, ''), 'medium'))) AS medium "
                f"FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS} SETTINGS "
                f"readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0{self._native_read_settings_suffix()}"
            )
            == printed
        )

    @parameterized.expand(
        [
            ("convert_currency_amount", "convertCurrency('USD', 'EUR', {})", "1"),
            ("convert_currency_from_currency", "convertCurrency({}, 'EUR', 1)", "event"),
            ("channel_source_lookup", "lookupPaidSourceType({})", "event"),
            ("channel_medium_lookup", "lookupOrganicMediumType({})", "event"),
            ("nullable_comparison", "({} = properties.b)", "properties.a"),
        ]
    )
    def test_nesting_that_multiplies_printed_sql_is_rejected(self, _name: str, template: str, innermost: str):
        def nested(depth: int) -> str:
            expr = innermost
            for _ in range(depth):
                expr = template.format(expr)
            return f"select {expr} from events"

        with patch("posthog.hogql.printer.clickhouse.MAX_PRINTED_SQL_LENGTH", 100_000):
            self._print(nested(2))
            with self.assertRaises(QueryError) as context:
                self._print(nested(12))

        assert str(context.exception) == PRINTED_SQL_TOO_LARGE_ERROR

    @parameterized.expand([("wide",), ("deep",), ("unaliased_column_names",)])
    def test_large_query_is_rejected_before_its_printed_sql_is_built(self, shape: str):
        child = "event"
        for _ in range(6):
            child = f"convertCurrency({child}, 'EUR', 1)"
        budget = 1_000_000
        assert budget // 2 < len(self._print(f"select {child} AS c from events")) < budget

        if shape == "wide":
            query = f"select {', '.join(f'{child} AS c{i}' for i in range(40))} from events"
        elif shape == "unaliased_column_names":
            query = f"select {', '.join(f'{child} + {i}' for i in range(40))} from events"
        else:
            nested = "event"
            for _ in range(40):
                nested = f"concat({child}, {nested})"
            query = f"select {nested} AS c from events"

        tracemalloc.start()
        try:
            with patch("posthog.hogql.printer.clickhouse.MAX_PRINTED_SQL_LENGTH", budget):
                with self.assertRaises(QueryError) as context:
                    if shape == "unaliased_column_names":
                        self._select_column_names(query)
                    else:
                        self._print(query)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert str(context.exception) == PRINTED_SQL_TOO_LARGE_ERROR
        assert peak < 20 * budget

    @staticmethod
    def _nested_comparison(depth: int, value: str) -> str:
        expr = f"concat('{value}', properties.a)"
        for _ in range(depth):
            expr = f"({expr} = properties.b)"
        return expr

    @parameterized.expand([("query",), ("expression",), ("unaliased_column_names",)])
    def test_query_that_inlines_a_value_too_often_is_rejected(self, shape: str):
        def run(exprs: list[str], context: HogQLContext) -> str:
            if shape == "query":
                return self._print(f"select {', '.join(exprs)} from events", context=context)
            if shape == "expression":
                return self._expr(f"tuple({', '.join(exprs)})", context=context)
            return ", ".join(self._select_column_names(f"select {', '.join(exprs)} from events"))

        nested = self._nested_comparison(2, "x" * 1_000)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        small_size = substituted_size(run([nested], context), context.values)
        # The value repeats once per nested comparison, so the inlined SQL is several times its placeholder form.
        assert small_size > 4_000

        with patch("posthog.hogql.printer.clickhouse.MAX_SUBSTITUTED_SQL_BYTES", small_size * 3 // 2):
            run([nested], HogQLContext(team_id=self.team.pk, enable_select_queries=True))
            with self.assertRaises(QueryError) as error:
                run([nested, nested], HogQLContext(team_id=self.team.pk, enable_select_queries=True))

        assert str(error.exception) == SUBSTITUTED_SQL_TOO_LARGE_ERROR

    def test_printed_sql_bound_counts_non_ascii_output_in_utf8_bytes(self):
        columns = ", ".join(f"{n} AS `{n}{'🦄' * 100}`" for n in range(40))
        query = f"select {columns} from events"
        printed = self._print(query)
        # Each unicorn is one character but four UTF-8 bytes, so a character count stays well under the bound.
        bound = len(printed.encode("utf-8")) // 2
        assert len(printed) < bound

        with patch("posthog.hogql.printer.clickhouse.MAX_PRINTED_SQL_LENGTH", bound):
            with self.assertRaises(QueryError) as error:
                self._print(query)

        assert str(error.exception) == PRINTED_SQL_TOO_LARGE_ERROR

    def test_unaliased_column_name_escapes_only_the_values_it_reads(self):
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        prepared = prepare_ast_for_printing(
            parse_select(f"select {self._nested_comparison(1, 'read')} from events where event = 'not read'"),
            context=context,
            dialect="clickhouse",
        )
        assert isinstance(prepared, ast.SelectQuery)
        print_prepared_ast(prepared, context=context, dialect="clickhouse")
        assert "not read" in context.values.values()

        with patch("posthog.hogql.printer.clickhouse.substitute_params", wraps=substitute_params) as substitute:
            ClickHousePrinter(context=context, stack=[prepared]).select_column_names(prepared)

        assert substitute.call_count == 1
        assert "not read" not in substitute.call_args.args[1].values()

    def test_currency_conversion(self):
        printed = self._print(
            "select convertCurrency('USD', 'EUR', 100, toDate('2021-01-01')) as currency",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        self.assertEqual(
            (
                f"SELECT if(equals(%(hogql_val_0)s, %(hogql_val_1)s), toDecimal128(100, 10), if(ifNull(dictGetOrDefault(`{CLICKHOUSE_DATABASE}`.`{EXCHANGE_RATE_DICTIONARY_NAME}`, 'rate', %(hogql_val_0)s, toDateOrNull(%(hogql_val_2)s), toDecimal64(0, 10)), toDecimal64(0, 10)) = 0, toDecimal128(0, 10), multiplyDecimal(divideDecimal(toDecimal128(100, 10), if(ifNull(dictGetOrDefault(`{CLICKHOUSE_DATABASE}`.`{EXCHANGE_RATE_DICTIONARY_NAME}`, 'rate', %(hogql_val_0)s, toDateOrNull(%(hogql_val_2)s), toDecimal64(0, 10)), toDecimal64(0, 10)) = 0, toDecimal128(1, 10), ifNull(dictGetOrDefault(`{CLICKHOUSE_DATABASE}`.`{EXCHANGE_RATE_DICTIONARY_NAME}`, 'rate', %(hogql_val_0)s, toDateOrNull(%(hogql_val_2)s), toDecimal64(0, 10)), toDecimal64(0, 10)))), dictGetOrDefault(`{CLICKHOUSE_DATABASE}`.`{EXCHANGE_RATE_DICTIONARY_NAME}`, 'rate', %(hogql_val_1)s, toDateOrNull(%(hogql_val_2)s), toDecimal64(0, 10))))) AS currency "
                "LIMIT 50000 SETTINGS readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0"
            ),
            printed,
        )

    def test_currency_conversion_without_date(self):
        printed = self._print(
            "select convertCurrency('USD', 'EUR', 100) as currency",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        self.assertEqual(
            (
                f"SELECT if(equals(%(hogql_val_0)s, %(hogql_val_1)s), toDecimal128(100, 10), if(ifNull(dictGetOrDefault(`{CLICKHOUSE_DATABASE}`.`{EXCHANGE_RATE_DICTIONARY_NAME}`, 'rate', %(hogql_val_0)s, today(), toDecimal64(0, 10)), toDecimal64(0, 10)) = 0, toDecimal128(0, 10), multiplyDecimal(divideDecimal(toDecimal128(100, 10), if(ifNull(dictGetOrDefault(`{CLICKHOUSE_DATABASE}`.`{EXCHANGE_RATE_DICTIONARY_NAME}`, 'rate', %(hogql_val_0)s, today(), toDecimal64(0, 10)), toDecimal64(0, 10)) = 0, toDecimal128(1, 10), ifNull(dictGetOrDefault(`{CLICKHOUSE_DATABASE}`.`{EXCHANGE_RATE_DICTIONARY_NAME}`, 'rate', %(hogql_val_0)s, today(), toDecimal64(0, 10)), toDecimal64(0, 10)))), dictGetOrDefault(`{CLICKHOUSE_DATABASE}`.`{EXCHANGE_RATE_DICTIONARY_NAME}`, 'rate', %(hogql_val_1)s, today(), toDecimal64(0, 10))))) AS currency "
                "LIMIT 50000 SETTINGS readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0"
            ),
            printed,
        )

    def test_currency_conversion_uses_decimal128(self):
        # Regression guard: a Decimal64 amount cast (scale 10) overflows above ~10^8 integer part (Code 407)
        # when summing converted amounts. The amount must be cast to Decimal128 so the divide/multiply path
        # is promoted. (The dictGetOrDefault defaults stay Decimal64 — they match the dict attribute type.)
        # test_currency_conversion asserts the full SQL; this makes the amount-cast requirement explicit.
        printed = self._print("select convertCurrency('USD', 'EUR', 100, toDate('2021-01-01')) as currency")
        self.assertIn("toDecimal128(100, 10)", printed)
        self.assertNotIn("toDecimal64(100", printed)

    def test_decimal_division_uses_divide_decimal(self):
        # Regression guard: dividing two Decimal columns whose scales differ (e.g. a warehouse
        # Decimal(38, 2) column over a Decimal(38, 18) one) makes ClickHouse's plain divide() derive a
        # negative result scale and error with "Decimal result's scale is less than argument's one".
        # divideDecimal derives a valid result scale instead, so the query runs. Non-division decimal
        # arithmetic (and non-decimal division) must stay on the plain operators.
        from posthog.hogql.database.models import DecimalDatabaseField

        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=Database())
        assert context.database is not None
        events = context.database.get_table("events")
        events.fields["wholesale"] = DecimalDatabaseField(name="wholesale", nullable=True)
        events.fields["rate"] = DecimalDatabaseField(name="rate", nullable=True)

        # The reported shape: a decimal column divided by nullIf(decimal_column, 0).
        printed = self._select("SELECT wholesale / nullIf(rate, 0) AS ratio FROM events", context)
        assert "divideDecimal(" in printed, printed
        assert "divide(" not in printed, printed

        # Multiplication of the same decimals is unaffected.
        printed_mult = self._select("SELECT wholesale * rate AS product FROM events", context)
        assert "multiply(" in printed_mult, printed_mult
        assert "divideDecimal" not in printed_mult, printed_mult

        # Non-decimal division still uses plain divide().
        printed_int = self._select("SELECT 10 / 3 AS q FROM events", context)
        assert "divide(10, 3)" in printed_int, printed_int
        assert "divideDecimal" not in printed_int, printed_int

        # An integer duration unifies with a decimal branch as a decimal, in HogQL and in ClickHouse.
        printed_branch = self._select(
            "SELECT if(event = 'x', toDate(timestamp) - toDate(timestamp), rate) / rate AS ratio FROM events",
            context,
        )
        assert "divideDecimal(" in printed_branch, printed_branch

    def test_sortable_semver(self):
        # Also test different capitalizations
        printed = self._print(
            """
                SELECT
                  sortableSemVer('1.2.3') AS semver1,
                  sortableSemver('1.2.3') AS semver2,
                  sortablesemver('1.2.3') AS semver3,
                  sOrTaBlEsEmVeR('1.2.3') AS semver4
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        strict_regex = "^\\\\s*v?((0|[1-9]\\\\d*)\\\\.(0|[1-9]\\\\d*)\\\\.(0|[1-9]\\\\d*))(?:[-+][^\\\\s]*)?\\\\s*$"
        self.assertEqual(
            (
                f"SELECT arrayMap(x -> toInt64OrNull(x), splitByChar('.', coalesce(nullIf(extract(assumeNotNull(%(hogql_val_0)s), '{strict_regex}'), ''), '_'))) AS semver1, "
                f"arrayMap(x -> toInt64OrNull(x), splitByChar('.', coalesce(nullIf(extract(assumeNotNull(%(hogql_val_1)s), '{strict_regex}'), ''), '_'))) AS semver2, "
                f"arrayMap(x -> toInt64OrNull(x), splitByChar('.', coalesce(nullIf(extract(assumeNotNull(%(hogql_val_2)s), '{strict_regex}'), ''), '_'))) AS semver3, "
                f"arrayMap(x -> toInt64OrNull(x), splitByChar('.', coalesce(nullIf(extract(assumeNotNull(%(hogql_val_3)s), '{strict_regex}'), ''), '_'))) AS semver4 "
                "LIMIT 50000 SETTINGS readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0"
            ),
            printed,
        )

    def test_get_survey_response(self):
        # Test with just question index (0) - dynamic key
        result = execute_hogql_query(
            team=self.team,
            query="SELECT getSurveyResponse(0) FROM events",
        )
        assert result.clickhouse is not None
        self.assertIn("coalesce", result.clickhouse)
        self.assertIn("nullIf", result.clickhouse)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertIn("events.properties.`$survey_response`", result.clickhouse)
            self.assertIn("events.properties.`$survey_questions`", result.clickhouse)
            self.assertNotIn("toJSONString(events.properties)", result.clickhouse)
            self.assertIn("JSONExtractString", result.clickhouse)
        else:
            self.assertIn("concat", result.clickhouse)
            # Always uses JSONExtractString for consistent String return type
            self.assertIn("JSONExtractString", result.clickhouse)

        # Test with question index and specific ID - static key
        result = execute_hogql_query(
            team=self.team,
            query="SELECT getSurveyResponse(1, 'question123') FROM events",
        )
        assert result.clickhouse is not None
        self.assertIn("coalesce", result.clickhouse)
        self.assertIn("nullIf", result.clickhouse)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertIn("events.properties.`$survey_response_question123`", result.clickhouse)
            self.assertNotIn("toJSONString(events.properties)", result.clickhouse)
        else:
            self.assertIn("JSONExtractString", result.clickhouse)

        # Test with multiple choice question
        result = execute_hogql_query(
            team=self.team,
            query="SELECT getSurveyResponse(2, 'abc123', true) FROM events",
        )
        assert result.clickhouse is not None
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertIn("isNotNull", result.clickhouse)
            self.assertNotIn("toJSONString(events.properties)", result.clickhouse)
        else:
            self.assertIn("JSONHas", result.clickhouse)
        self.assertIn("JSONExtractArrayRaw", result.clickhouse)
        self.assertIn("if(", result.clickhouse)

        result = execute_hogql_query(
            team=self.team,
            query="SELECT getSurveyResponse(2, '', true) FROM events",
        )
        assert result.clickhouse is not None
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertIn("events.properties.`$survey_questions`", result.clickhouse)
            self.assertIn("events.properties.`$survey_response_2`", result.clickhouse)
            self.assertNotIn("toJSONString(events.properties)", result.clickhouse)
        else:
            self.assertIn("concat", result.clickhouse)
            self.assertIn("JSONHas", result.clickhouse)

    def test_get_survey_response_with_numeric_property_type(self):
        """Test that getSurveyResponse returns consistent types even when property has Numeric type.

        Regression test for a bug where PropertySwapper would wrap the index-based
        property access with toFloat() when $survey_response had type=Numeric in
        PropertyDefinition, causing a ClickHouse type mismatch error:
        "There is no supertype for types String, Float64"
        """
        PropertyDefinition.objects.create(
            team=self.team,
            project_id=self.team.project_id,
            name="$survey_response",
            property_type=PropertyType.Numeric,
            type=PropertyDefinition.Type.EVENT,
        )

        # This should NOT raise a ClickHouse error about type mismatch
        # Before the fix, this would fail with:
        # "There is no supertype for types String, Float64 because some of them
        # are String/FixedString/Enum and some of them are not"
        result = execute_hogql_query(
            team=self.team,
            query="SELECT getSurveyResponse(0) FROM events",
        )

        # Query should execute successfully (even with no results)
        assert result.clickhouse is not None
        # Both branches of coalesce should return String type (via JSONExtractString)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertIn("toString(accurateCastOrNull", result.clickhouse)
            self.assertNotIn("toJSONString(events.properties)", result.clickhouse)
        else:
            self.assertIn("JSONExtractString", result.clickhouse)
            # Should NOT contain Float64 casting which would cause type mismatch
            self.assertNotIn("accurateCastOrNull", result.clickhouse)
            self.assertNotIn("Float64", result.clickhouse)

    def test_unique_survey_submissions_filter(self):
        printed = self._print(
            "select uuid from events where uniqueSurveySubmissionsFilter('survey123')",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        # Should contain subquery with argMax for deduplication
        # String literals are parameterized, so check for structure instead
        self.assertIn("argMax", printed)
        self.assertIn("globalIn(events.uuid", printed)
        self.assertIn("SELECT argMax(events.uuid", printed)
        self.assertIn(f"FROM {self._events_table_ref()} WHERE", printed)
        self.assertIn("GROUP BY", printed)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertIn("events.properties.`$survey_id`", printed)
            # The grouping key must read the property as a JSON subcolumn, not extract from the blob.
            self.assertIn("events.properties.`$survey_submission_id`", printed)
            self.assertNotIn("JSONExtractRaw(events.properties", printed)
        else:
            self.assertIn("JSONExtractRaw(events.properties", printed)

    def test_unique_survey_submissions_filter_with_timestamps(self):
        printed = self._print(
            "select uuid from events where uniqueSurveySubmissionsFilter('survey123', '2025-01-01', '2025-01-31')",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )

        self.assertIn("events.timestamp", printed)
        self.assertIn("greaterOrEquals", printed)
        self.assertIn("lessOrEquals", printed)

    def test_unique_survey_submissions_filter_with_datetime_placeholders(self):
        printed = self._print(
            "select uuid from events where uniqueSurveySubmissionsFilter('survey123', {start_date}, {end_date})",
            placeholders={
                "start_date": ast.Constant(value=datetime(2025, 1, 1, 0, 0, 0)),
                "end_date": ast.Constant(value=datetime(2025, 1, 31, 23, 59, 59)),
            },
            settings=HogQLGlobalSettings(max_execution_time=10),
        )

        self.assertIn("events.timestamp", printed)
        self.assertIn("greaterOrEquals", printed)
        self.assertIn("lessOrEquals", printed)

    def test_override_timezone(self):
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=Database(None, WeekStartDay.SUNDAY),
        )
        context.database.get_table("events").fields["test_date"] = DateDatabaseField(name="test_date")  # type: ignore

        self.assertEqual(
            self._select(
                """
                SELECT toDateTime(timestamp)               as ts,
                       toDateTime(timestamp, 'US/Pacific') as tsz,
                       now()                               as now,
                       now('US/Pacific')                   as nowz
                FROM events
                """,
                context,
            ),
            self._with_active_events_table(
                f"SELECT toDateTime(toTimeZone(events.timestamp, %(hogql_val_0)s), %(hogql_val_1)s) AS ts, toDateTime(toTimeZone(events.timestamp, %(hogql_val_2)s), %(hogql_val_3)s) AS tsz, now64(6, %(hogql_val_4)s) AS now, now64(6, %(hogql_val_5)s) AS nowz FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT {MAX_SELECT_RETURNED_ROWS}"
            ),
        )
        self.assertEqual(
            context.values,
            {
                "hogql_val_0": "UTC",
                "hogql_val_1": "UTC",
                "hogql_val_2": "UTC",
                "hogql_val_3": "US/Pacific",
                "hogql_val_4": "UTC",
                "hogql_val_5": "US/Pacific",
            },
        )

    def test_trim_leading_trailing_both(self):
        printed = self._print(
            "select trim(LEADING 'xy' FROM 'media') as a, trim(TRAILING 'xy' FROM 'media') as b, trim(BOTH 'xy' FROM 'media') as c",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert printed == (
            f"SELECT trim(LEADING %(hogql_val_1)s FROM %(hogql_val_0)s) AS a, trim(TRAILING %(hogql_val_3)s FROM %(hogql_val_2)s) AS b, trim(BOTH %(hogql_val_5)s FROM %(hogql_val_4)s) AS c LIMIT {MAX_SELECT_RETURNED_ROWS} SETTINGS "
            "readonly=2, max_execution_time=10, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0"
        )
        printed2 = self._print(
            "select trimLeft('media', 'xy') as a, trimRight('media', 'xy') as b, trim('media', 'xy') as c",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert printed2 == printed

    def test_case_insensitive_functions(self):
        context = HogQLContext(team_id=self.team.pk)
        self.assertEqual(
            self._expr("CoALESce(1)", context),
            "coalesce(1)",
        )
        self.assertEqual(
            self._expr("SuM(1)", context),
            "sum(1)",
        )

    def test_inline_persons(self):
        printed = self._print(
            "select persons.id as person_id from events join persons on persons.id = events.person_id and persons.id in (1,2,3)",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert f"AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), in(id, tuple(1, 2, 3)))" in printed
        assert "in(persons.id, tuple(1, 2, 3))" not in printed

    def test_dont_inline_persons(self):
        printed = self._print(
            "select persons.id as person_id from events join persons on persons.id = events.person_id and persons.id = 1",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert f"AS id FROM person WHERE equals(person.team_id, {self.team.pk})" in printed

    def test_inline_persons_alias(self):
        printed = self._print(
            """
            select p1.id as p1_id
            from events
                     join persons as p1 on p1.id = events.person_id and p1.id in (1, 2, 3)
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert f"AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), in(id, tuple(1, 2, 3)))" in printed
        assert "in(p1.id, tuple(1, 2, 3))" not in printed

    def test_inline_persons_filter_reads_an_unqualified_persons_field(self):
        printed = self._print(
            """
            select count() from events as e
                     join persons as p on e.person_id = p.id
                         and p.id in JSONExtract(properties, 'allowed_ids', 'Array(UUID)')
            where e.event = '$pageview'
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        persons_subselect = printed.split("FROM person WHERE")[-1].split(") AS p")[0]
        assert "in(id, JSONExtract(person.properties" in persons_subselect

    def test_inline_persons_filter_reads_an_unqualified_persons_property_chain(self):
        printed = self._print(
            """
            select count() from events as e
                     join persons as p on e.person_id = p.id and p.id in properties.ids
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert "in(id, " in printed.split("FROM person WHERE")[-1].split(") AS p")[0]

    def test_inline_persons_moves_an_unqualified_filter_next_to_a_held_one(self):
        printed = self._print(
            """
            select count() from events as e
                     join persons as p on e.person_id = p.id
                         and p.id in JSONExtract(properties, 'ids', 'Array(UUID)')
                         and p.id in (1, 2)
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        persons_subselect = printed.split("FROM person WHERE")[-1].split(") AS p")[0]
        assert "in(id, JSONExtract(person.properties" in persons_subselect
        assert "in(id, tuple(1, 2))" in persons_subselect
        assert "in(p.id" not in printed

    def test_inline_persons_subquery_that_reads_an_outer_cte(self):
        printed = self._print(
            """
            with fc as (select person_id from events where event = 'x')
            select count() from events as e
                     join persons as p on e.person_id = p.id and p.id in (select person_id from fc)
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert (
            f"AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), globalIn(id, (SELECT fc.person_id AS person_id FROM fc)))"
            in printed
        )

    def test_inline_persons_in_a_persons_join_nested_in_another_persons_join_filter(self):
        printed = self._print(
            """
            select count() from events as e
                     join persons as p on p.id = e.person_id
                         and p.id in (
                             select pp.id from events as e2
                             join persons as pp on pp.id = e2.person_id and pp.id in (7, 8)
                         )
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert f"AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), in(id, tuple(7, 8)))" in printed
        assert "in(pp.id, tuple(7, 8))" not in printed

    def test_inline_persons_subquery_that_reads_a_lazy_join(self):
        printed = self._print(
            """
            select p1.id as p1_id
            from events
                     join persons as p1 on p1.id = events.person_id
                         and p1.id in (select person_id from events where person.properties.email = 'a@example.com')
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert f"AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), globalIn(id, (SELECT" in printed
        assert "globalIn(p1.id" not in printed

    @parameterized.expand([("right", "RIGHT JOIN"), ("full", "FULL OUTER JOIN")])
    def test_keeps_the_persons_filter_in_the_join_when_the_join_keeps_unmatched_persons(self, _name, join):
        printed = self._print(
            f"""
            select p1.id as p1_id
            from events
                     {join} persons as p1 on p1.id = events.person_id
                         and p1.id in (select person_id from events where event = '$pageview')
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert "globalIn(p1.id, (SELECT" in printed
        assert "AS id FROM person WHERE and(equals(person.team_id" not in printed

    def test_inline_persons_when_the_join_constraint_reads_a_lazy_join_of_persons(self):
        printed = self._print(
            """
            select count()
            from events
                     join persons as p1 on p1.pdi.distinct_id = events.distinct_id
                         and p1.id in (select person_id from events where event = '$pageview')
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert f"FROM person WHERE and(equals(person.team_id, {self.team.pk}), globalIn(id, (SELECT" in printed
        assert "p1.id, (SELECT" not in printed

    def test_persons_join_filter_keeps_json_string_extraction(self):
        printed = self._print(
            """
            select p1.id as p1_id
            from events
                     join persons as p1 on p1.id = events.person_id
                         and p1.id in (select id from persons where JSONExtractString(properties, 'name') = 'a')
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert "JSONExtractString(" in printed.split("AS p1 ON")[0].split("FROM person WHERE")[-1]

    def test_inline_persons_over_an_outer_cte_when_the_join_constraint_reads_a_lazy_join_of_persons(self):
        printed = self._print(
            """
            with fc as (select person_id from events where event = 'x')
            select count()
            from events
                     join persons as p1 on p1.pdi.distinct_id = events.distinct_id
                         and p1.id in (select person_id from fc)
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert "globalIn(id, (SELECT" in printed or "in(id, (SELECT" in printed

    def test_two_joins(self):
        printed = self._print(
            """
            select p1.id as p1_id, p2.id as p2_id
            from events
                     join persons as p1 on p1.id = events.person_id and p1.id in (1, 2, 3)
                     join persons as p2 on p2.id = events.person_id and p2.id in (4, 5, 6)
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert f"AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), in(id, tuple(1, 2, 3)))" in printed
        assert f"AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), in(id, tuple(4, 5, 6)))" in printed
        assert "in(p1.id, tuple(1, 2, 3))" not in printed
        assert "in(p2.id, tuple(4, 5, 6))" not in printed

    def test_two_clauses(self):
        printed = self._print(
            """
            select p1.id as p1_id, p2.id as p2_id
            from events
                     join persons as p1 on p1.id in (7, 8, 9) and p1.id = events.person_id and p1.id in (1, 2, 3)
                     join persons as p2 on p2.id = events.person_id and p2.id in (4, 5, 6)
            """,
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert (
            f"AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), in(id, tuple(7, 8, 9)), in(id, tuple(1, 2, 3)))"
            in printed
        )
        assert f"AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), in(id, tuple(4, 5, 6)))" in printed

    @parameterized.expand(
        [
            ("cohort_first", "p.id in cohort {cohort} and p.id in (1, 2)", "in(id, tuple(1, 2)))", "in(p.id, (SELECT"),
            ("cohort_last", "p.id in (1, 2) and p.id in cohort {cohort}", "in(id, tuple(1, 2)))", "in(p.id, (SELECT"),
            (
                "two_plain_in",
                "p.id in (1, 2) and p.id in cohort {cohort} and p.id in (3, 4)",
                "in(id, tuple(1, 2)), in(id, tuple(3, 4)))",
                "in(p.id, (SELECT",
            ),
            (
                "subquery_in",
                "p.id in cohort {cohort} and p.id in (select person_id from events where event = 'x')",
                "globalIn(id, (SELECT",
                "in(p.id, (SELECT",
            ),
            (
                "not_in_cohort",
                "p.id not in cohort {cohort} and p.id in (1, 2)",
                "in(id, tuple(1, 2)))",
                "notIn(p.id, (SELECT",
            ),
        ]
    )
    def test_inline_persons_next_to_a_cohort_conjunct(self, _name, conjuncts, inlined, kept_in_join):
        cohort = Cohort.objects.create(team=self.team, name="static cohort", is_static=True, created_by=self.user)
        printed = self._print(
            f"select count() from events as e join persons as p on p.id = e.person_id and {conjuncts.format(cohort=cohort.pk)}",
            settings=HogQLGlobalSettings(max_execution_time=10),
        )
        assert f"AS id FROM person WHERE and(equals(person.team_id, {self.team.pk}), {inlined}" in printed
        assert kept_in_join in printed
        assert "in(p.id, tuple(" not in printed

    def test_print_hogql_aggregation_function_uses_hogql_function_names(self):
        query = parse_expr("avgArray([1, 2, 3])")
        printed, _ = prepare_and_print_ast(query, HogQLContext(team_id=self.team.pk), dialect="hogql")
        assert printed == "avgArray([1, 2, 3])"

    def test_print_percentage_call_alias(self):
        printed = self._print("SELECT concat('%', 'word', '%') LIMIT 1")

        assert (
            printed
            == "SELECT concat(%(hogql_val_0)s, %(hogql_val_1)s, %(hogql_val_2)s) AS `concat('', 'word', '')` LIMIT 1"
        )

    def test_print_hogql_output_format(self):
        printed = self._print(
            "select 1 limit 1",
            context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, output_format="ArrowStream"),
            dialect="hogql",
        )
        assert printed == "SELECT 1 LIMIT 1"

    def test_print_clickhouse_output_format(self):
        printed = self._print(
            "select 1 limit 1",
            context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, output_format="ArrowStream"),
        )
        assert printed == "SELECT 1 LIMIT 1 FORMAT ArrowStream"

    def test_print_clickhouse_output_format_union(self):
        printed = self._print(
            "select 1 limit 1 union all select 2 limit 1",
            context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, output_format="ArrowStream"),
        )
        assert printed == "SELECT 1 LIMIT 1 UNION ALL SELECT 2 LIMIT 1 FORMAT ArrowStream"

    def test_print_clickhouse_output_format_union_with_nested_union_subquery(self):
        printed = self._print(
            "select * from (select 1 as num union all select 2 as num) limit 2",
            context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, output_format="ArrowStream"),
        )
        assert (
            printed == "SELECT num AS num FROM (SELECT 1 AS num UNION ALL SELECT 2 AS num) LIMIT 2 FORMAT ArrowStream"
        )

    def test_print_hogql_in_cohort(self):
        Cohort.objects.create(team=self.team, name="some fake cohort", created_by=self.user)
        query = parse_select(
            "select event from events where event = 'purchase' and person_id in cohort 'some fake cohort'"
        )
        printed = print_prepared_ast(
            query,
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            dialect="hogql",
        )
        assert (
            printed
            == "SELECT event FROM events WHERE and(equals(event, 'purchase'), person_id IN COHORT 'some fake cohort') LIMIT 50000"
        )

    def test_print_hogql_not_in_cohort(self):
        Cohort.objects.create(team=self.team, name="some fake cohort", created_by=self.user)
        query = parse_select(
            "select event from events where event = 'purchase' and person_id not in cohort 'some fake cohort'"
        )
        printed = print_prepared_ast(
            query,
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            dialect="hogql",
        )
        assert (
            printed
            == "SELECT event FROM events WHERE and(equals(event, 'purchase'), person_id NOT IN COHORT 'some fake cohort') LIMIT 50000"
        )

    def test_can_call_parametric_function(self):
        printed = self._print("SELECT arrayReduce('sum', [1, 2, 3])")
        assert printed == (
            "SELECT arrayReduce(%(hogql_val_0)s, [1, 2, 3]) AS `arrayReduce('sum', [1, 2, 3])` LIMIT 50000"
        )

    def test_dropped_hidden_alias_still_reserves_type_based_name(self):
        subquery_type = ast.SelectQueryType(
            columns={"toDate(period_end)": ast.DateType(), "period_end": ast.DateType()}
        )

        query = ast.SelectQuery(
            select=[
                ast.Alias(
                    alias="toDate(period_end)",
                    expr=ast.Field(
                        chain=["toDate(period_end)"],
                        type=ast.FieldType(name="toDate(period_end)", table_type=subquery_type),
                    ),
                    hidden=True,
                ),
                ast.Call(
                    name="toDate",
                    args=[
                        ast.Field(
                            chain=["period_end"],
                            type=ast.FieldType(name="period_end", table_type=subquery_type),
                        )
                    ],
                ),
                ast.Alias(
                    alias="toDate(period_end)",
                    expr=ast.Field(
                        chain=["toDate(period_end)"],
                        type=ast.FieldType(name="toDate(period_end)", table_type=subquery_type),
                        from_asterisk=True,
                    ),
                    hidden=True,
                ),
            ]
        )

        printed = print_prepared_ast(
            query,
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            dialect="clickhouse",
        )

        assert (
            printed
            == "SELECT `toDate(period_end)`, toDate(period_end), `toDate(period_end)` AS `toDate(period_end)` LIMIT 50000"
        )

    def test_can_call_parametric_function_from_placeholder(self):
        printed = self._print("SELECT arrayReduce({f}, [1, 2, 3])", placeholders={"f": ast.Constant(value="sum")})
        assert printed == (
            "SELECT arrayReduce(%(hogql_val_0)s, [1, 2, 3]) AS `arrayReduce('sum', [1, 2, 3])` LIMIT 50000"
        )

    def test_fails_on_parametric_function_with_no_arguments(self):
        query = parse_select("SELECT arrayReduce()")
        with pytest.raises(QueryError, match="Missing arguments in function 'arrayReduce'"):
            prepare_and_print_ast(
                query,
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                dialect="clickhouse",
            )

    def test_fails_on_parametric_function_numeric(self):
        query = parse_select("SELECT arrayReduce(1, [1, 2, 3])")
        with pytest.raises(
            QueryError, match="Expected constant string as first arg in function 'arrayReduce', got IntegerType '1'"
        ):
            prepare_and_print_ast(
                query,
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                dialect="clickhouse",
            )

    def test_fails_on_parametric_function_lambda(self):
        query = parse_select("SELECT arrayReduce(x -> x, [1, 2, 3])")
        with pytest.raises(
            QueryError, match="Expected constant string as first arg in function 'arrayReduce', got Lambda"
        ):
            prepare_and_print_ast(
                query,
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                dialect="clickhouse",
            )

    def test_fails_on_parametric_function_expression(self):
        query = parse_select("SELECT arrayReduce('ev' + 'il', [1, 2, 3])")
        with pytest.raises(
            QueryError, match="Expected constant string as first arg in function 'arrayReduce', got ArithmeticOperation"
        ):
            prepare_and_print_ast(
                query,
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                dialect="clickhouse",
            )

    def test_fails_on_parametric_function_missing(self):
        query = parse_select("SELECT arrayReduce('evil', [1, 2, 3])")
        with pytest.raises(QueryError, match="Invalid parametric function in 'arrayReduce', 'evil' is not supported."):
            prepare_and_print_ast(
                query,
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                dialect="clickhouse",
            )

    def test_fails_on_parametric_function_invalid(self):
        query = parse_select("SELECT arrayReduce('array_agg', [1, 2, 3])")
        with pytest.raises(
            QueryError, match="Invalid parametric function in 'arrayReduce', 'array_agg' is not supported."
        ):
            prepare_and_print_ast(
                query,
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                dialect="clickhouse",
            )

    def test_fails_on_parametric_function_with_evil_placeholder(self):
        query = parse_select("SELECT arrayReduce({f}, [1, 2, 3])", placeholders={"f": ast.Constant(value="evil")})
        with pytest.raises(QueryError, match="Invalid parametric function in 'arrayReduce', 'evil' is not supported."):
            prepare_and_print_ast(
                query,
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                dialect="clickhouse",
            )

    def test_fails_on_placeholder_macro_expansion_depth_limit(self):
        query = parse_select(
            """
            SELECT date_part('year', date_part('year', date_part('year', date_part('year', date_part('year', date_part('year', date_part('year', date_part('year', date_part('year', now())))))))))
            """
        )
        with pytest.raises(QueryError, match="exceeded maximum placeholder macro depth"):
            prepare_and_print_ast(
                query,
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                dialect="clickhouse",
            )

    def test_date_part_macro_does_not_expand_exponentially(self):
        sql = self._select("SELECT date_part('year', date_part('year', date_part('year', now())))")

        assert "arrayMap((part, dt) -> multiIf" in sql
        assert sql.count("now()") == 1
        assert len(sql) < 3_000

    def test_team_id_guarding_events(self):
        sql = self._select(
            "SELECT event FROM events",
        )
        assert sql == self._with_active_events_table(
            f"SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk}) LIMIT 50000"
        )

    @parameterized.expand(
        [
            ("global_joins_with_optimize", True, True),
            ("global_joins_without_optimize", True, False),
            ("no_global_joins_with_optimize", False, True),
            ("no_global_joins_without_optimize", False, False),
        ]
    )
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_s3_tables_global_join_with_cte(self, name, using_global_joins, optimize_projections):
        with mock.patch("posthog.hogql.resolver.USE_GLOBAL_JOINS", using_global_joins):
            credential = DataWarehouseCredential.objects.create(
                team=self.team, access_key="key", access_secret="secret"
            )
            DataWarehouseTable.objects.create(
                team=self.team,
                name="test_table",
                format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
                url_pattern="http://s3/folder/",
                credential=credential,
                columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True}},
            )
            modifiers = HogQLQueryModifiers(optimizeProjections=optimize_projections)
            context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
            printed = self._select(
                """
                WITH some_remote_table AS
                         (SELECT *
                          FROM test_table)
                SELECT event
                FROM events
                         JOIN some_remote_table ON events.event = toString(some_remote_table.id)""",
                context=context,
            )

            if using_global_joins:
                assert "GLOBAL JOIN" in printed
            else:
                assert "GLOBAL JOIN" not in printed

            assert clean_varying_query_parts(printed, replace_all_numbers=False) == self._schema_snapshot()

    @parameterized.expand([[True], [False]])
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_s3_tables_global_join_with_cte_nested(self, using_global_joins):
        with mock.patch("posthog.hogql.resolver.USE_GLOBAL_JOINS", using_global_joins):
            credential = DataWarehouseCredential.objects.create(
                team=self.team, access_key="key", access_secret="secret"
            )
            DataWarehouseTable.objects.create(
                team=self.team,
                name="test_table",
                format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
                url_pattern="http://s3/folder/",
                credential=credential,
                columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True}},
            )
            printed = self._select(
                """
                                   WITH some_remote_table AS
                                            (SELECT e.event, t.id
                                             FROM events e
                                                      JOIN test_table t on toString(t.id) = e.event)
                                   SELECT some_remote_table.event
                                   FROM events
                                            JOIN some_remote_table ON events.event = toString(some_remote_table.id)"""
            )

            if using_global_joins:
                assert "GLOBAL JOIN" in printed
            else:
                assert "GLOBAL JOIN" not in printed

            assert clean_varying_query_parts(printed, replace_all_numbers=False) == self._schema_snapshot()

    @parameterized.expand([[True], [False]])
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_s3_tables_global_join_with_multiple_joins(self, using_global_joins):
        with mock.patch("posthog.hogql.resolver.USE_GLOBAL_JOINS", using_global_joins):
            credential = DataWarehouseCredential.objects.create(
                team=self.team, access_key="key", access_secret="secret"
            )
            DataWarehouseTable.objects.create(
                team=self.team,
                name="test_table",
                format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
                url_pattern="http://s3/folder/",
                credential=credential,
                columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True}},
            )
            printed = self._select(
                """
                                   SELECT e.event, s.event, t.id
                                   FROM events e
                                            JOIN (SELECT event from events) as s ON e.event = s.event
                                            LEFT JOIN test_table t on e.event = toString(t.id)"""
            )

            if using_global_joins:
                assert "GLOBAL JOIN" in printed  # Join #1
                assert "GLOBAL LEFT JOIN" in printed  # Join #2
            else:
                assert "GLOBAL JOIN" not in printed  # Join #1
                assert "GLOBAL LEFT JOIN" not in printed  # Join #2

            assert clean_varying_query_parts(printed, replace_all_numbers=False) == self._schema_snapshot()

    @parameterized.expand([[True], [False]])
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_s3_tables_global_join_with_in_and_property_type(self, using_global_joins):
        with mock.patch("posthog.hogql.resolver.USE_GLOBAL_JOINS", using_global_joins):
            credential = DataWarehouseCredential.objects.create(
                team=self.team, access_key="key", access_secret="secret"
            )
            DataWarehouseTable.objects.create(
                team=self.team,
                name="test_table",
                format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
                url_pattern="http://s3/folder/",
                credential=credential,
                columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True}},
            )

            printed = self._select(
                """
                                   SELECT event
                                   FROM events
                                   WHERE properties.$browser IN (SELECT id
                                                                 FROM test_table)"""
            )

            if using_global_joins:
                assert "globalIn" in printed
            else:
                assert "globalIn" not in printed

            assert clean_varying_query_parts(printed, replace_all_numbers=False) == self._schema_snapshot()

    @parameterized.expand(
        [
            (SessionTableVersion.V1, "IN", "globalIn"),
            (SessionTableVersion.V1, "NOT IN", "globalNotIn"),
            (SessionTableVersion.V2, "IN", "globalIn"),
            (SessionTableVersion.V2, "NOT IN", "globalNotIn"),
            (SessionTableVersion.V3, "IN", "globalIn"),
            (SessionTableVersion.V3, "NOT IN", "globalNotIn"),
        ]
    )
    def test_sessions_filter_by_event_subquery_uses_global_in(self, version, op, expected):
        modifiers = HogQLQueryModifiers(sessionTableVersion=version)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
        printed = self._select(
            f"""
            SELECT session_id
            FROM sessions
            WHERE session_id {op} (SELECT $session_id FROM events WHERE event = 'payment_confirm_clicked')
            """,
            context=context,
        )
        assert expected in printed, f"expected {expected} in:\n{printed}"

    @parameterized.expand([("IN", "globalIn"), ("NOT IN", "globalNotIn")])
    def test_sessions_filter_by_event_subquery_uses_global_in_with_alias(self, op, expected):
        modifiers = HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V3)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
        printed = self._select(
            f"""
            SELECT s.session_id
            FROM sessions AS s
            WHERE s.session_id {op} (SELECT $session_id FROM events)
            """,
            context=context,
        )
        assert expected in printed, f"expected {expected} in:\n{printed}"

    @parameterized.expand([("IN", "globalIn"), ("NOT IN", "globalNotIn")])
    def test_events_filter_by_sessions_subquery_uses_global_in(self, op, expected):
        modifiers = HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V3)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
        select = f"""
            SELECT uuid
            FROM events
            WHERE $session_id {op} (SELECT session_id FROM sessions)
            """
        printed = self._select(select, context=context)
        assert expected in printed, f"expected {expected} in:\n{printed}"
        hogql, _ = prepare_and_print_ast(
            parse_select(select),
            HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers),
            "hogql",
        )
        assert expected in self._select(
            hogql, context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
        )

    @parameterized.expand(
        [
            (
                "in_events_subquery",
                "SELECT uuid FROM events WHERE event IN (SELECT event FROM events WHERE timestamp > now() - toIntervalDay(1))",
                "globalIn(",
            ),
            (
                "not_in_events_subquery",
                "SELECT event FROM events WHERE person_id NOT IN (SELECT person_id FROM events WHERE event = 'signup')",
                "globalNotIn(",
            ),
            (
                "nested_events_subquery",
                "SELECT event FROM events WHERE distinct_id IN (SELECT distinct_id FROM (SELECT distinct_id FROM events WHERE event = 'signup'))",
                "globalIn(",
            ),
            (
                "nullable_left_not_in_keeps_rows_on_null",
                "SELECT event FROM events WHERE nullIf(event, '') NOT IN (SELECT event FROM events WHERE event = 'signup')",
                "ifNull(globalNotIn(",
            ),
            (
                "in_log_entries_subquery",
                "SELECT session_id FROM session_replay_events WHERE session_id IN (SELECT log_source_id FROM log_entries WHERE log_source = 'session_replay')",
                "globalIn(",
            ),
            (
                "not_in_log_entries_subquery",
                "SELECT session_id FROM session_replay_events WHERE session_id NOT IN (SELECT log_source_id FROM log_entries WHERE log_source = 'session_replay')",
                "globalNotIn(",
            ),
            (
                "in_console_logs_log_entries_subquery",
                "SELECT session_id FROM session_replay_events WHERE session_id IN (SELECT log_source_id FROM console_logs_log_entries WHERE message ILIKE '%error%')",
                "globalIn(",
            ),
            (
                "in_batch_export_log_entries_subquery",
                "SELECT event FROM events WHERE event IN (SELECT instance_id FROM batch_export_log_entries WHERE level = 'ERROR')",
                "globalIn(",
            ),
            (
                "in_flag_evaluations_subquery",
                "SELECT event FROM events WHERE distinct_id IN (SELECT distinct_id FROM posthog.flag_evaluations WHERE flag_key = 'beta')",
                "globalIn(",
            ),
            (
                "not_in_flag_evaluations_subquery",
                "SELECT distinct_id FROM posthog.flag_evaluations WHERE distinct_id NOT IN (SELECT distinct_id FROM posthog.flag_evaluations WHERE flag_key = 'beta')",
                "globalNotIn(",
            ),
            (
                "in_document_embeddings_subquery",
                "SELECT document_id FROM document_embeddings WHERE model_name = 'text-embedding-3-small-1536' AND document_id IN (SELECT document_id FROM document_embeddings WHERE model_name = 'text-embedding-3-small-1536' AND product = 'signals')",
                "globalIn(",
            ),
            (
                "in_model_specific_embeddings_subquery",
                "SELECT document_id FROM document_embeddings_text_embedding_3_small_1536 WHERE document_id IN (SELECT document_id FROM document_embeddings_text_embedding_3_small_1536 WHERE product = 'signals')",
                "globalIn(",
            ),
        ]
    )
    def test_sharded_in_subqueries_promoted_to_global(self, _name, select, expected):
        # A per-shard re-executed IN-subquery over a sharded table costs shard-count times
        # the subquery; GLOBAL IN builds the set once and ships it.
        with patch("products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled", return_value=True):
            printed = self._select(select)
        assert expected in printed, f"expected {expected} in:\n{printed}"

    @parameterized.expand(
        [
            ("non_sharded_subquery", "SELECT event FROM events WHERE person_id IN (SELECT id FROM persons)"),
            ("constant_tuple", "SELECT event FROM events WHERE event IN ('signup', 'login')"),
        ]
    )
    def test_non_sharded_in_right_hand_sides_stay_plain(self, _name, select):
        printed = self._select(select)
        assert "globalIn" not in printed, f"did not expect globalIn in:\n{printed}"
        assert "globalNotIn" not in printed, f"did not expect globalNotIn in:\n{printed}"

    @parameterized.expand(
        [
            ("global_joins_with_optimize", True, True),
            ("global_joins_without_optimize", True, False),
            ("no_global_joins_with_optimize", False, True),
            ("no_global_joins_without_optimize", False, False),
        ]
    )
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_s3_tables_global_join_anonymous_tables(self, name, using_global_joins, optimize_projections):
        with mock.patch("posthog.hogql.resolver.USE_GLOBAL_JOINS", using_global_joins):
            credential = DataWarehouseCredential.objects.create(
                team=self.team, access_key="key", access_secret="secret"
            )
            DataWarehouseTable.objects.create(
                team=self.team,
                name="test_table",
                format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
                url_pattern="http://s3/folder/",
                credential=credential,
                columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True}},
            )

            modifiers = HogQLQueryModifiers(optimizeProjections=optimize_projections)
            context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
            printed = self._select(
                """
                select e.event, ij.remote_id
                from events e
                         inner join (select *
                                     from (select p.id as person_id, rt.id as remote_id
                                           from persons p
                                                    left join (select *
                                                               from test_table) rt on rt.id = p.id)) as ij
                                    on e.event = ij.remote_id""",
                context=context,
            )

            if using_global_joins:
                assert "GLOBAL INNER JOIN" in printed
            else:
                assert "GLOBAL INNER JOIN" not in printed

            assert clean_varying_query_parts(printed, replace_all_numbers=False) == self._schema_snapshot()

    @parameterized.expand([("with_optimize_projections", True), ("without_optimize_projections", False)])
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_projection_pushdown_simple_asterisk_subquery(self, name, optimize_projections):
        """Test that SELECT event FROM (SELECT * FROM events) prunes unused columns when optimized"""
        modifiers = HogQLQueryModifiers(optimizeProjections=optimize_projections)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
        result = self._select("SELECT event FROM (SELECT * FROM events) AS sub", context)

        assert clean_varying_query_parts(result, replace_all_numbers=False) == self._schema_snapshot()

    @parameterized.expand([("with_optimize_projections", True), ("without_optimize_projections", False)])
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_projection_pushdown_nested_subqueries(self, name, optimize_projections):
        """Test projection pushdown through multiple nested subquery levels"""
        modifiers = HogQLQueryModifiers(optimizeProjections=optimize_projections)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
        result = self._select(
            """
            SELECT event
            FROM (SELECT *
                  FROM (SELECT *
                        FROM events) AS inner) AS outer
            """,
            context,
        )

        assert clean_varying_query_parts(result, replace_all_numbers=False) == self._schema_snapshot()

    @parameterized.expand([("with_optimize_projections", True), ("without_optimize_projections", False)])
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_projection_pushdown_preserves_where_columns(self, name, optimize_projections):
        """Test that columns used in WHERE clauses are preserved even with optimization"""
        modifiers = HogQLQueryModifiers(optimizeProjections=optimize_projections)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
        result = self._select(
            """
            SELECT event
            FROM (SELECT * FROM events) AS sub
            WHERE distinct_id = 'test'
            """,
            context,
        )

        assert clean_varying_query_parts(result, replace_all_numbers=False) == self._schema_snapshot()

    @parameterized.expand([("with_optimize_projections", True), ("without_optimize_projections", False)])
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_projection_pushdown_preserves_join_columns(self, name, optimize_projections):
        """Test that columns used in JOIN conditions are preserved"""
        modifiers = HogQLQueryModifiers(optimizeProjections=optimize_projections)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
        result = self._select(
            """
            SELECT e.event
            FROM (SELECT * FROM events) AS e
                     LEFT JOIN persons ON persons.id = e.person_id
            """,
            context,
        )

        assert clean_varying_query_parts(result, replace_all_numbers=False) == self._schema_snapshot()

    @parameterized.expand([("with_optimize_projections", True), ("without_optimize_projections", False)])
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_projection_pushdown_no_asterisk_unchanged(self, name, optimize_projections):
        """Test that queries without asterisks remain unchanged"""
        modifiers = HogQLQueryModifiers(optimizeProjections=optimize_projections)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
        result = self._select("SELECT event FROM (SELECT event, distinct_id FROM events) AS sub", context)

        assert clean_varying_query_parts(result, replace_all_numbers=False) == self._schema_snapshot()

    def test_cte_with_alias_in_join_clickhouse(self):
        """Test that CTETableAliasType properly prints in ClickHouse dialect with qualified fields"""
        result = self._select(
            """
            WITH
                exposures AS (SELECT event AS person_id, timestamp AS exposure_time FROM events),
                conversions AS (SELECT event AS person_id, timestamp AS conversion_time FROM events)
            SELECT
                e.person_id,
                e.exposure_time,
                c.conversion_time
            FROM exposures AS e
            LEFT JOIN conversions AS c ON e.person_id = c.person_id AND c.conversion_time >= e.exposure_time
            """
        )

        # The key assertion: JOIN constraint fields should be qualified with CTE aliases
        self.assertIn("equals(e.person_id, c.person_id)", result)
        # timestamp fields get wrapped in toTimeZone, but the important part is the alias qualification
        self.assertIn("c.conversion_time", result)
        self.assertIn("e.exposure_time", result)
        # Verify the greaterOrEquals comparison exists with the qualified fields
        self.assertIn("greaterOrEquals(toTimeZone(c.conversion_time", result)
        self.assertIn("toTimeZone(e.exposure_time", result)
        # Verify CTE aliasing in FROM/JOIN clauses
        self.assertIn("FROM exposures AS e", result)
        self.assertIn("LEFT JOIN conversions AS c", result)

    def test_cte_non_aliased_with_aliased_join_clickhouse(self):
        """Test mixing non-aliased and aliased CTEs in ClickHouse output"""
        result = self._select(
            """
            WITH users AS (SELECT event AS user_id, timestamp FROM events)
            SELECT users.user_id, u2.user_id, users.timestamp
            FROM users
            LEFT JOIN users AS u2 ON users.user_id = u2.user_id
            """
        )

        # Non-aliased CTE: fields qualified with CTE name
        self.assertIn("users.user_id", result)
        self.assertIn("users.timestamp", result)
        # Aliased CTE: fields qualified with alias
        self.assertIn("u2.user_id", result)
        # JOIN constraint should have both
        self.assertIn("equals(users.user_id, u2.user_id)", result)
        # Verify table references
        self.assertIn("FROM users", result)
        self.assertIn("LEFT JOIN users AS u2", result)

    def test_cte_multiple_aliases_same_cte_clickhouse(self):
        """Test that the same CTE can be joined multiple times with different aliases"""
        result = self._select(
            """
            WITH base AS (SELECT event AS id FROM events)
            SELECT b1.id, b2.id, b3.id
            FROM base AS b1
            LEFT JOIN base AS b2 ON b1.id = b2.id
            LEFT JOIN base AS b3 ON b2.id = b3.id
            """
        )

        # All three aliases should be present and properly qualified
        self.assertIn("b1.id", result)
        self.assertIn("b2.id", result)
        self.assertIn("b3.id", result)
        # JOIN constraints should use the right aliases
        self.assertIn("equals(b1.id, b2.id)", result)
        self.assertIn("equals(b2.id, b3.id)", result)
        # Table aliases in FROM/JOIN
        self.assertIn("FROM base AS b1", result)
        self.assertIn("LEFT JOIN base AS b2", result)
        self.assertIn("LEFT JOIN base AS b3", result)

    def test_final_keyword_not_supported(self):
        with self.assertRaises(QueryError) as e:
            self._select("SELECT * FROM events FINAL")
        self.assertEqual("The FINAL keyword is not supported in HogQL as it causes slow queries", str(e.exception))

        with self.assertRaises(QueryError) as e:
            self._select("SELECT * FROM events FINAL WHERE timestamp > '2026-01-01'")
        self.assertEqual("The FINAL keyword is not supported in HogQL as it causes slow queries", str(e.exception))

    @parameterized.expand(
        [
            # Integer types
            ("int", "event::int", "toInt64(events.event)"),
            ("integer", "event::integer", "toInt64(events.event)"),
            ("int_upper", "event::INT", "toInt64(events.event)"),
            # Float types
            ("float", "event::float", "toFloat64(events.event)"),
            ("double", "event::double", "toFloat64(events.event)"),
            ("double_precision", 'event::"double precision"', "toFloat64(events.event)"),
            ("real", "event::real", "toFloat64(events.event)"),
            # String types
            ("text", "event::text", "toString(events.event)"),
            ("varchar", "event::varchar", "toString(events.event)"),
            ("char", "event::char", "toString(events.event)"),
            ("string", "event::string", "toString(events.event)"),
            # Boolean types
            ("boolean", "event::boolean", "accurateCastOrNull(events.event, 'Bool')"),
            ("bool", "event::bool", "accurateCastOrNull(events.event, 'Bool')"),
            # Date type
            ("date", "event::date", "toDate(events.event)"),
            # Constant cast
            ("const_int", "'123'::int", "toInt64(%(hogql_val_0)s)"),
            ("const_float", "123.45::float", "toFloat64(123.45)"),
        ]
    )
    def test_postgres_style_cast(self, name, expr, expected):
        self.assertEqual(self._expr(expr), expected)

    def test_postgres_style_cast_datetime(self):
        # DateTime types include timezone, test separately
        self.assertIn("toDateTime(events.event", self._expr("event::datetime"))
        self.assertIn("toDateTime(events.event", self._expr("event::timestamp"))
        self.assertIn("toDateTime(events.event", self._expr("event::timestamptz"))

    def test_postgres_style_cast_unsupported_type(self):
        with self.assertRaises(QueryError) as ctx:
            self._expr("event::unsupported_type")
        self.assertIn("Unsupported type cast", str(ctx.exception))

    @parameterized.expand(
        [
            ("int", "accurateCast('1', 'Int64')"),
            ("nullable", "accurateCastOrNull('1', 'Nullable(Int64)')"),
            ("array", "accurateCast('[]', 'Array(String)')"),
            ("datetime", "accurateCast('2024-01-01', 'DateTime64(6, \\'UTC\\')')"),
        ]
    )
    def test_accurate_cast_known_type_names_print(self, _name, expr):
        assert "accurateCast" in self._expr(expr)

    def test_accurate_cast_unknown_type_name_rejected(self):
        with self.assertRaises(QueryError) as ctx:
            self._expr("accurateCast('1', 'TotallyMadeUpType')")
        self.assertIn("Unsupported type in accurateCast", str(ctx.exception))

    def test_accurate_cast_non_constant_type_name_rejected(self):
        with self.assertRaises(QueryError) as ctx:
            self._expr("accurateCast('1', concat('Int', '64'))")
        self.assertIn("constant string type name", str(ctx.exception))

    @parameterized.expand(
        [
            ("json_extract_nested", "JSONExtract(properties, 'content', 1, 'Array(Int64)')", "JSONExtract"),
            ("json_extract_no_path", "JSONExtract('[1]', 'Array(Nullable(Int64))')", "JSONExtract"),
            (
                "json_extract_keys_and_values",
                "JSONExtractKeysAndValues(properties, 'content', 'String')",
                "JSONExtractKeysAndValues",
            ),
            (
                "json_extract_folded_constant",
                "JSONExtract(properties, 'content', concat('Array(', 'String', ')'))",
                "JSONExtract",
            ),
            (
                "default_value_of_type_name",
                "defaultValueOfTypeName('Array(Nullable(Int64))')",
                "defaultValueOfTypeName",
            ),
            (
                "default_value_of_type_name_folded_constant",
                "defaultValueOfTypeName(concat('U', 'Int64'))",
                "defaultValueOfTypeName",
            ),
        ]
    )
    def test_type_name_functions_print(self, _name, expr, function_name):
        assert function_name in self._expr(expr)

    @parameterized.expand(
        [
            ("json_extract_words", "JSONExtract(properties.content, 1, 'content class years')", "JSONExtract", "last"),
            ("json_extract_empty", "JSONExtract('{}', 'a', '')", "JSONExtract", "last"),
            ("json_extract_unbalanced", "JSONExtract('{}', 'a', 'Array(Int64')", "JSONExtract", "last"),
            (
                "json_extract_keys_and_values_words",
                "JSONExtractKeysAndValues(properties, 'content', 'key value')",
                "JSONExtractKeysAndValues",
                "last",
            ),
            ("default_value_of_type_name_empty", "defaultValueOfTypeName('')", "defaultValueOfTypeName", "first"),
            (
                "default_value_of_type_name_words",
                "defaultValueOfTypeName('content class years')",
                "defaultValueOfTypeName",
                "first",
            ),
        ]
    )
    def test_invalid_type_name_rejected(self, _name, expr, function_name, position):
        with self.assertRaises(QueryError) as ctx:
            self._expr(expr)
        assert f"The {position} argument of {function_name} must be a ClickHouse data type" in str(ctx.exception)

    def test_cte_materialization_hint_materialized(self):
        self.assertEqual(
            self._select(
                """
                WITH some_cte AS MATERIALIZED (SELECT event FROM events)
                SELECT event FROM some_cte
                """,
            ),
            self._with_active_events_table(
                f"WITH some_cte AS MATERIALIZED (SELECT events.event AS event FROM events WHERE equals(events.team_id, {self.team.pk})) "
                "SELECT some_cte.event AS event FROM some_cte LIMIT 50000"
            ),
        )

    def test_cte_materialization_hint_not_materialized_not_supported(self):
        with self.assertRaises(ImpossibleASTError) as ctx:
            self._select(
                """
                WITH some_cte AS NOT MATERIALIZED (SELECT event FROM events)
                SELECT event FROM some_cte
                """,
            )
        self.assertIn("NOT MATERIALIZED", str(ctx.exception))

    def test_cte_column_name_list_not_supported(self):
        with self.assertRaises(NotImplementedError):
            self._select(
                "WITH stats(a, b) AS (SELECT event, timestamp FROM events) SELECT a, b FROM stats",
            )

    def test_cte_using_key_not_supported(self):
        with self.assertRaises(ImpossibleASTError) as ctx:
            self._select(
                "WITH x USING KEY (a) AS (SELECT 1 AS a, 2 AS b) SELECT * FROM x",
            )
        self.assertIn("not supported", str(ctx.exception))

    def test_projection_pushdown_cte_with_lazy_table_join(self):
        modifiers = HogQLQueryModifiers(optimizeProjections=True)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers)
        # Pruning the CTE should not leave stale LazyTableType references
        # in SelectQueryType.columns that cause KeyError during lazy table resolution
        self._select(
            """
            WITH combined AS (SELECT * FROM persons LIMIT 10)
            SELECT 1 FROM events AS e LEFT JOIN combined AS c ON e.distinct_id = c.id
            """,
            context=context,
        )

    @parameterized.expand(
        [
            (
                "eq_direct_field",
                "$session_id = 'a1b2c3d4-e5f6-7890-abcd-ef1234567890'",
                "equals(events.`$session_id_uuid`, toUInt128(accurateCastOrNull(%(hogql_val_0)s, 'UUID')))",
            ),
            (
                "neq_direct_field",
                "$session_id != 'a1b2c3d4-e5f6-7890-abcd-ef1234567890'",
                "notEquals(events.`$session_id_uuid`, toUInt128(accurateCastOrNull(%(hogql_val_0)s, 'UUID')))",
            ),
            (
                "eq_constant_on_left",
                "'a1b2c3d4-e5f6-7890-abcd-ef1234567890' = $session_id",
                "equals(events.`$session_id_uuid`, toUInt128(accurateCastOrNull(%(hogql_val_0)s, 'UUID')))",
            ),
            (
                # Under the JSON schema the property-access form keeps the resolver's generic
                # nullable-comparison guard; it is redundant next to the uuid equality but does
                # not block the uuid index.
                "eq_property_access",
                "properties.$session_id = 'a1b2c3d4-e5f6-7890-abcd-ef1234567890'",
                "equals(events.`$session_id_uuid`, toUInt128(accurateCastOrNull(%(hogql_val_0)s, 'UUID')))",
            ),
            (
                "in_operation",
                "$session_id IN ('a1b2c3d4-e5f6-7890-abcd-ef1234567890', 'b2c3d4e5-f6a7-8901-bcde-f12345678901')",
                "in(events.`$session_id_uuid`, tuple(toUInt128(accurateCastOrNull(%(hogql_val_0)s, 'UUID')), toUInt128(accurateCastOrNull(%(hogql_val_1)s, 'UUID'))))",
            ),
            (
                "not_in_operation",
                "$session_id NOT IN ('a1b2c3d4-e5f6-7890-abcd-ef1234567890', 'b2c3d4e5-f6a7-8901-bcde-f12345678901')",
                "notIn(events.`$session_id_uuid`, tuple(toUInt128(accurateCastOrNull(%(hogql_val_0)s, 'UUID')), toUInt128(accurateCastOrNull(%(hogql_val_1)s, 'UUID'))))",
            ),
            (
                "eq_uppercase_uuid",
                "$session_id = 'A1B2C3D4-E5F6-7890-ABCD-EF1234567890'",
                "equals(events.`$session_id_uuid`, toUInt128(accurateCastOrNull(%(hogql_val_0)s, 'UUID')))",
            ),
        ]
    )
    def test_session_id_uuid_optimization(self, _name, expr, expected):
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            expected = expected.replace(
                "events.`$session_id_uuid`", "toUInt128(toUUIDOrNull(events.properties.`$session_id`))"
            )
        self.assertEqual(self._expr(expr), expected)

    @parameterized.expand(
        [
            ("non_uuid_string", "$session_id = 'not-a-uuid'"),
            ("non_string_constant", "$session_id = 123"),
            ("in_with_non_uuid", "$session_id IN ('a1b2c3d4-e5f6-7890-abcd-ef1234567890', 'not-a-uuid')"),
            # SQL injection attempts — none of these are valid UUIDs, so the optimization is
            # skipped and values go through the normal parameterized query path (%(hogql_val_N)s)
            ("sqli_uuid_with_suffix", "$session_id = 'a1b2c3d4-e5f6-7890-abcd-ef1234567890; DROP TABLE events'"),
            ("sqli_uuid_with_parens", "$session_id = 'a1b2c3d4-e5f6-7890-abcd-ef123456789()'"),
            ("sqli_overlong_hex", "$session_id = 'a1b2c3d4-e5f6-7890-abcd-ef12345678901'"),
            ("sqli_short_hex", "$session_id = 'a1b2c3d4-e5f6-7890-abcd-ef123456789'"),
            ("sqli_non_hex_chars", "$session_id = 'g1b2c3d4-e5f6-7890-abcd-ef1234567890'"),
            (
                "sqli_in_with_injection",
                "$session_id IN ('a1b2c3d4-e5f6-7890-abcd-ef1234567890', '1; DROP TABLE events')",
            ),
        ]
    )
    def test_session_id_uuid_optimization_skipped(self, _name, expr):
        result = self._expr(expr)
        self.assertNotIn("$session_id_uuid", result)

    @parameterized.expand(
        [
            (
                "single_level_struct",
                {
                    "membership": {
                        "clickhouse": "Tuple(type String, tier String)",
                        "hogql": "StructDatabaseField",
                        "valid": True,
                        "fields": {
                            "type": {"clickhouse": "String", "hogql": "string", "valid": True},
                            "tier": {"clickhouse": "String", "hogql": "string", "valid": True},
                        },
                    }
                },
                "SELECT membership.type FROM members",
                "tupleElement(members.membership",
                "JSONExtractRaw(members.membership",
            ),
            (
                "nested_struct",
                {
                    "customer": {
                        "clickhouse": "Tuple(address Tuple(city String))",
                        "hogql": "StructDatabaseField",
                        "valid": True,
                        "fields": {
                            "address": {
                                "clickhouse": "Tuple(city String)",
                                "hogql": "StructDatabaseField",
                                "valid": True,
                                "fields": {
                                    "city": {
                                        "clickhouse": "String",
                                        "hogql": "string",
                                        "valid": True,
                                    },
                                },
                            }
                        },
                    }
                },
                "SELECT customer.address.city FROM members",
                "tupleElement(tupleElement(members.customer",
                "JSONExtractRaw(members.customer",
            ),
        ]
    )
    def test_data_warehouse_struct_dot_notation_emits_tuple_element(
        self, _name, columns, query, expected_substring, forbidden_substring
    ):
        """Regression test for #58480.

        Parquet struct columns surface in HogQL as ``StructDatabaseField``
        backed by a ClickHouse ``Tuple(...)`` column. Dot notation on these
        columns must emit ``tupleElement(col, 'field')`` (chained for nested
        structs) rather than the ``JSONExtractRaw(col, 'field')`` chain used
        for JSON-string columns, because ClickHouse rejects ``JSONExtractRaw``
        on a ``Tuple`` argument with ``illegal type: Tuple(...)``.
        """
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="key", access_secret="secret")
        DataWarehouseTable.objects.create(
            team=self.team,
            name="members",
            format="Parquet",
            url_pattern="http://s3/folder/",
            credential=credential,
            columns=columns,
        )

        printed = self._select(query)

        self.assertNotIn(forbidden_substring, printed)
        self.assertIn(expected_substring, printed)


class TestNewEventsSchemaDefaults(BaseTest):
    @parameterized.expand([("json", True), ("legacy", False)])
    def test_hogql_events_table_uses_configured_schema(self, _name: str, use_new_events_schema: bool) -> None:
        # The instance setting's constance default is seeded from the same env var, so in
        # json-mode CI override_settings alone still resolves to json via the fallback —
        # pin the instance settings too.
        with (
            override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=use_new_events_schema),
            override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA", use_new_events_schema),
            override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", ""),
        ):
            printed, _ = prepare_and_print_ast(
                parse_select("SELECT properties.schema_test_property FROM events"),
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                "clickhouse",
                settings=HogQLGlobalSettings(),
            )
            printed_without_events, _ = prepare_and_print_ast(
                parse_select("SELECT id FROM persons"),
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                "clickhouse",
                settings=HogQLGlobalSettings(),
            )

        # Only a read of the native table needs ClickHouse to unescape stored dotted keys, and an older
        # ClickHouse rejects the setting name, so it must not leak onto other queries.
        self.assertNotIn("json_type_escape_dots_in_keys", printed_without_events)
        self.assertNotIn("output_format_json_escape_forward_slashes", printed_without_events)
        if use_new_events_schema:
            self.assertIn("FROM events_json AS events", printed)
            self.assertIn("events.properties.schema_test_property", printed)
            self.assertNotIn("JSONExtractRaw", printed)
            self.assertIn("json_type_escape_dots_in_keys=1", printed)
            self.assertIn("output_format_json_escape_forward_slashes=0", printed)
        else:
            self.assertIn("FROM events ", printed)
            self.assertIn("JSONExtractRaw(events.properties", printed)
            self.assertNotIn("json_type_escape_dots_in_keys", printed)
            self.assertNotIn("output_format_json_escape_forward_slashes", printed)


@snapshot_clickhouse_queries
class TestMaterializedColumnOptimization(ClickhouseTestMixin, APIBaseTest):
    maxDiff = None
    allow_dual_schema_snapshots = True

    def setUp(self) -> None:
        super().setUp()
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            sync_execute(f"TRUNCATE TABLE {EVENTS_JSON_DATA_TABLE}")

    def _json_dynamic_subcolumn_expr(self, root: str, property_name: str, *, as_json: bool = False) -> str:
        return json_dynamic_read_sql(root, [property_name], as_json=as_json)

    def _json_dynamic_property_expr(
        self, property_name: str, table_alias: str = "events", *, as_json: bool = False
    ) -> str:
        return self._json_dynamic_subcolumn_expr(f"{table_alias}.properties", property_name, as_json=as_json)

    def _expr(
        self,
        query: str,
        context: Optional[HogQLContext] = None,
    ) -> str:
        node = parse_expr(query)
        context = context or HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        select_query = ast.SelectQuery(select=[node], select_from=ast.JoinExpr(table=ast.Field(chain=["events"])))
        prepared_select_query: ast.SelectQuery = cast(
            ast.SelectQuery,
            prepare_ast_for_printing(select_query, context=context, dialect="clickhouse", stack=[select_query]),
        )
        return print_prepared_ast(
            prepared_select_query.select[0],
            context=context,
            dialect="clickhouse",
            stack=[prepared_select_query],
        )

    def _test_materialized_column_comparison(
        self,
        input_expression: str,
        expected_query: str,
        expected_context_values: Mapping[str, Any] | None = None,
        optimization_mode: MaterializedColumnsOptimizationMode | None = None,
    ) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            modifiers=HogQLQueryModifiers(
                materializationMode=MaterializationMode.AUTO,
                materializedColumnsOptimizationMode=optimization_mode,
            ),
        )
        printed_expr = self._expr(input_expression, context)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            baseline_context = HogQLContext(
                team_id=self.team.pk,
                modifiers=HogQLQueryModifiers(
                    materializationMode=MaterializationMode.DISABLED,
                    materializedColumnsOptimizationMode=optimization_mode,
                ),
            )
            baseline_expr = self._expr(input_expression, baseline_context)
            self.assertEqual(printed_expr % context.values, baseline_expr % baseline_context.values)
            self.assertNotIn("mat_", printed_expr)
            self.assertNotIn("JSONExtractRaw(events.properties", printed_expr)
            return

        assert printed_expr == expected_query

        if expected_context_values is not None:
            self.assertLessEqual(expected_context_values.items(), context.values.items())

    def test_materialized_column_optimized_equality_comparison_non_nullable(self) -> None:
        # Non-nullable columns don't need any wrapping
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop = 'some_value'",
                f"equals(events.{mat_col.name}, %(hogql_val_0)s)",
                {"hogql_val_0": "some_value"},
            )
            self._test_materialized_column_comparison(
                "'some_value' = properties.test_prop",
                f"equals(events.{mat_col.name}, %(hogql_val_0)s)",
                {"hogql_val_0": "some_value"},
            )
            self._test_materialized_column_comparison(
                "properties.test_prop != 'some_value'",
                f"notEquals(events.{mat_col.name}, %(hogql_val_0)s)",
                {"hogql_val_0": "some_value"},
            )
            self._test_materialized_column_comparison(
                "'some_value' != properties.test_prop",
                f"notEquals(events.{mat_col.name}, %(hogql_val_0)s)",
                {"hogql_val_0": "some_value"},
            )

    def test_materialized_column_optimized_equality_comparison_nullable(self) -> None:
        # Nullable columns need wrapping to handle NULL properly
        with materialized("events", "test_prop", is_nullable=True) as mat_col:
            # equals: use AND IS NOT NULL to preserve skip index usage
            self._test_materialized_column_comparison(
                "properties.test_prop = 'some_value'",
                f"and(equals(events.{mat_col.name}, %(hogql_val_0)s), isNotNull(events.{mat_col.name}))",
                {"hogql_val_0": "some_value"},
            )
            self._test_materialized_column_comparison(
                "'some_value' = properties.test_prop",
                f"and(equals(events.{mat_col.name}, %(hogql_val_0)s), isNotNull(events.{mat_col.name}))",
                {"hogql_val_0": "some_value"},
            )
            # notEquals: use ifNull since skip index is less important here
            self._test_materialized_column_comparison(
                "properties.test_prop != 'some_value'",
                f"ifNull(notEquals(events.{mat_col.name}, %(hogql_val_0)s), 1)",
                {"hogql_val_0": "some_value"},
            )
            self._test_materialized_column_comparison(
                "'some_value' != properties.test_prop",
                f"ifNull(notEquals(events.{mat_col.name}, %(hogql_val_0)s), 1)",
                {"hogql_val_0": "some_value"},
            )

    def test_materialized_column_equality_not_optimized_for_empty_string(self) -> None:
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop = ''",
                f"ifNull(equals(nullIf(nullIf(events.{mat_col.name}, ''), 'null'), %(hogql_val_0)s), 0)",
            )

    def test_materialized_column_equality_not_optimized_for_null_string(self) -> None:
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop = 'null'",
                f"ifNull(equals(nullIf(nullIf(events.{mat_col.name}, ''), 'null'), %(hogql_val_0)s), 0)",
            )

    def test_materialized_column_equality_not_optimized_for_non_string_constant(self) -> None:
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop = 123",
                f"ifNull(equals(nullIf(nullIf(events.{mat_col.name}, ''), 'null'), 123), 0)",
            )

    def test_materialized_column_equality_not_optimized_for_null_comparison(self) -> None:
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop = null",
                f"isNull(nullIf(nullIf(events.{mat_col.name}, ''), 'null'))",
            )

    @parameterized.expand(
        [
            # (input_op, expected_ch_fn)
            ("<", "less"),
            ("<=", "lessOrEquals"),
            (">", "greater"),
            (">=", "greaterOrEquals"),
        ]
    )
    def test_materialized_column_optimized_range_comparison_non_nullable(self, op: str, ch_fn: str) -> None:
        # Non-nullable: drop the ``nullIf(nullIf(..., ''), 'null')`` wrapper (opaque to minmax) and inline the sentinel exclusion as ``notEquals`` clauses so the bare comparison can use the index.
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                f"properties.test_prop {op} 'some_value'",
                f"and({ch_fn}(events.{mat_col.name}, %(hogql_val_0)s), "
                f"notEquals(events.{mat_col.name}, ''), "
                f"notEquals(events.{mat_col.name}, 'null'))",
                {"hogql_val_0": "some_value"},
            )

    @parameterized.expand(
        [
            ("<", "less"),
            ("<=", "lessOrEquals"),
            (">", "greater"),
            (">=", "greaterOrEquals"),
        ]
    )
    def test_materialized_column_optimized_range_comparison_nullable(self, op: str, ch_fn: str) -> None:
        # Nullable: replace ``ifNull(less(col, x), 0)`` (opaque to minmax) with ``(less(col, x) AND col IS NOT NULL)`` — same WHERE semantics (``NULL AND FALSE = FALSE``), minmax-friendly.
        with materialized("events", "test_prop", is_nullable=True) as mat_col:
            self._test_materialized_column_comparison(
                f"properties.test_prop {op} 'some_value'",
                f"and({ch_fn}(events.{mat_col.name}, %(hogql_val_0)s), isNotNull(events.{mat_col.name}))",
                {"hogql_val_0": "some_value"},
            )

    def test_materialized_column_range_comparison_not_optimized_for_null_constant(self) -> None:
        # ``col < null`` is NULL for every row → false in WHERE; the printer constant-folds to ``'0'``. The rewrite bails on the null constant so the fold path is reached — a naive ``(less(col, NULL) AND col IS NOT NULL)`` would hide it.
        with materialized("events", "test_prop", is_nullable=True):
            self._test_materialized_column_comparison(
                "properties.test_prop < null",
                "0",
            )

    def test_materialized_column_range_comparison_only_when_property_on_left(self) -> None:
        # property_to_expr always puts the column on the left; the reverse form falls back to the default ``ifNull`` wrap rather than guessing a flipped op.
        with materialized("events", "test_prop", is_nullable=True) as mat_col:
            self._test_materialized_column_comparison(
                "'some_value' < properties.test_prop",
                f"ifNull(less(%(hogql_val_0)s, events.{mat_col.name}), 0)",
                {"hogql_val_0": "some_value"},
            )

    def test_materialized_column_range_comparison_not_optimized_for_numeric_property_type(self) -> None:
        PropertyDefinition.objects.create(
            team=self.team,
            project_id=self.team.project_id,
            name="numeric_test_prop",
            property_type=PropertyType.Numeric,
            type=PropertyDefinition.Type.EVENT,
        )

        with materialized("events", "numeric_test_prop", is_nullable=True, create_minmax_index=True) as mat_col:
            printed = self._expr("properties.numeric_test_prop < 5")

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            # A numeric comparison casts the bare JSON path instead of going through the string read.
            assert "accurateCastOrNull(events.properties.numeric_test_prop, 'Float64')" in printed
            assert mat_col.name not in printed
        else:
            assert f"less(accurateCastOrNull(events.{mat_col.name}," in printed
            assert f"less(events.{mat_col.name}," not in printed

    def test_materialized_column_range_comparison_not_optimized_for_datetime_property_type(self) -> None:
        PropertyDefinition.objects.create(
            team=self.team,
            project_id=self.team.project_id,
            name="datetime_test_prop",
            property_type=PropertyType.Datetime,
            type=PropertyDefinition.Type.EVENT,
        )

        with materialized("events", "datetime_test_prop", is_nullable=True, create_minmax_index=True) as mat_col:
            printed = self._expr("properties.datetime_test_prop < toDateTime('2024-01-15')")

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert self._json_dynamic_property_expr("datetime_test_prop") in printed
            assert mat_col.name not in printed
        else:
            assert f"less(parseDateTime64BestEffortOrNull(events.{mat_col.name}," in printed
            assert f"less(events.{mat_col.name}," not in printed

    @patch("posthog.clickhouse.materialized_columns.get_enabled_materialized_columns_by_table")
    def test_materialized_column_range_comparison_uses_typed_numeric_source(self, mock_matcols_by_table) -> None:
        from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails

        PropertyDefinition.objects.create(
            team=self.team,
            project_id=self.team.project_id,
            name="numeric_test_prop",
            property_type=PropertyType.Numeric,
            type=PropertyDefinition.Type.EVENT,
        )
        mock_mat_col = MaterializedColumn(
            name="mat_numeric_test_prop",
            details=MaterializedColumnDetails(
                table_column="properties", property_name="numeric_test_prop", is_disabled=False
            ),
            is_nullable=True,
            column_type="Nullable(Float64)",
            has_minmax_index=True,
        )
        mock_matcols_by_table.return_value = {"events": {("numeric_test_prop", "properties"): mock_mat_col}}

        printed = self._expr("properties.numeric_test_prop < 5")

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            # A numeric comparison casts the bare JSON path instead of going through the string read.
            assert "accurateCastOrNull(events.properties.numeric_test_prop, 'Float64')" in printed
            assert "mat_numeric_test_prop" not in printed
            assert "accurateCastOrNull" in printed
        else:
            assert "less(events." in printed
            assert "mat_numeric_test_prop" in printed
            assert "accurateCastOrNull" not in printed

    @patch("posthog.clickhouse.materialized_columns.get_enabled_materialized_columns_by_table")
    def test_materialized_column_range_comparison_uses_typed_datetime_source(self, mock_matcols_by_table) -> None:
        from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails

        PropertyDefinition.objects.create(
            team=self.team,
            project_id=self.team.project_id,
            name="datetime_test_prop",
            property_type=PropertyType.Datetime,
            type=PropertyDefinition.Type.EVENT,
        )
        mock_mat_col = MaterializedColumn(
            name="mat_datetime_test_prop",
            details=MaterializedColumnDetails(
                table_column="properties", property_name="datetime_test_prop", is_disabled=False
            ),
            is_nullable=True,
            column_type="Nullable(DateTime64(6, 'UTC'))",
            has_minmax_index=True,
        )
        mock_matcols_by_table.return_value = {"events": {("datetime_test_prop", "properties"): mock_mat_col}}

        printed = self._expr("properties.datetime_test_prop < '2024-01-15'")

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert self._json_dynamic_property_expr("datetime_test_prop") in printed
            assert "mat_datetime_test_prop" not in printed
            assert "parseDateTime64BestEffortOrNull" in printed
        else:
            assert "less(events." in printed
            assert "mat_datetime_test_prop" in printed
            assert "toDateTime64(" in printed
            assert "parseDateTime64BestEffortOrNull" not in printed

    @patch("posthog.clickhouse.materialized_columns.get_enabled_materialized_columns_by_table")
    def test_materialized_column_range_comparison_skips_non_nullable_numeric_source(
        self, mock_matcols_by_table
    ) -> None:
        from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails

        PropertyDefinition.objects.create(
            team=self.team,
            project_id=self.team.project_id,
            name="numeric_test_prop",
            property_type=PropertyType.Numeric,
            type=PropertyDefinition.Type.EVENT,
        )
        mock_mat_col = MaterializedColumn(
            name="mat_numeric_test_prop",
            details=MaterializedColumnDetails(
                table_column="properties", property_name="numeric_test_prop", is_disabled=False
            ),
            is_nullable=False,
            column_type="Float64",
            has_minmax_index=True,
        )
        mock_matcols_by_table.return_value = {"events": {("numeric_test_prop", "properties"): mock_mat_col}}

        printed = self._expr("properties.numeric_test_prop < 5")

        # A non-nullable Float64 column stores 0 for missing JSON, so the bare minmax rewrite would
        # match rows where the property is absent. The optimization must be skipped (no bare column).
        assert "less(events.mat_numeric_test_prop, " not in printed

    @parameterized.expand(
        [
            # Nullable: only actual JSON null / missing keys are SQL NULL — ``''`` and ``'null'`` are real values that compare lexically (``'' < 'mango'`` matches ``d_empty``, ``'null' >= 'mango'`` matches ``d_null_str`` since ``'n' > 'm'``).
            ("nullable", True, [("d_empty",), ("d_low",)], [("d_high",), ("d_mid",), ("d_null_str",)]),
            # Non-nullable: ``''`` and ``'null'`` are also NULL sentinels; the rewrite's inline ``notEquals`` clauses exclude them from both LT and GTE results.
            ("not nullable", False, [("d_low",)], [("d_high",), ("d_mid",)]),
        ]
    )
    def test_materialized_column_range_optimization_returns_correct_results(
        self,
        _: str,
        is_nullable: bool,
        expected_lt_mango: list[tuple[str]],
        expected_gte_mango: list[tuple[str]],
    ) -> None:
        # End-to-end: rewrite preserves the printer's prior semantics for both nullability flavors AND ClickHouse picks up the minmax index. Companion to ``test_materialized_column_optimization_returns_correct_results`` below.
        # Unique event name so the queries below see only this test's events. Postgres teams roll back
        # between tests but ClickHouse events don't, so a reused team_id can carry foreign events from
        # another test class into an un-scoped `FROM events` query.
        event_name = "mat_col_opt_range_test"
        with materialized("events", "test_prop", create_minmax_index=True, is_nullable=is_nullable) as mat_col:
            _create_event(team=self.team, distinct_id="d_low", event=event_name, properties={"test_prop": "apple"})
            _create_event(team=self.team, distinct_id="d_mid", event=event_name, properties={"test_prop": "mango"})
            _create_event(team=self.team, distinct_id="d_high", event=event_name, properties={"test_prop": "zebra"})
            _create_event(team=self.team, distinct_id="d_empty", event=event_name, properties={"test_prop": ""})
            _create_event(team=self.team, distinct_id="d_null_str", event=event_name, properties={"test_prop": "null"})
            _create_event(team=self.team, distinct_id="d_missing", event=event_name, properties={})
            _create_event(team=self.team, distinct_id="d_null", event=event_name, properties={"test_prop": None})

            index_name = get_minmax_index_name(mat_col.name)
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                # The native table has no materialized column, so '' and 'null' are values in both flavors.
                expected_lt_mango = [("d_empty",), ("d_low",)]
                expected_gte_mango = [("d_high",), ("d_mid",), ("d_null_str",)]

            lt_result = execute_hogql_query(
                team=self.team,
                query=f"SELECT distinct_id FROM events WHERE event = '{event_name}' AND properties.test_prop < 'mango' ORDER BY distinct_id",
            )
            self.assertEqual(lt_result.results, expected_lt_mango)
            assert lt_result.clickhouse is not None
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert index_name not in lt_result.clickhouse
                assert self._json_dynamic_property_expr("test_prop") in lt_result.clickhouse
            else:
                assert get_index_from_explain(lt_result.clickhouse, index_name), (
                    f"Expected skip index {index_name} to be used for `<`"
                )

            gte_result = execute_hogql_query(
                team=self.team,
                query=f"SELECT distinct_id FROM events WHERE event = '{event_name}' AND properties.test_prop >= 'mango' ORDER BY distinct_id",
            )
            self.assertEqual(gte_result.results, expected_gte_mango)
            assert gte_result.clickhouse is not None
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert index_name not in gte_result.clickhouse
                assert self._json_dynamic_property_expr("test_prop") in gte_result.clickhouse
            else:
                assert get_index_from_explain(gte_result.clickhouse, index_name), (
                    f"Expected skip index {index_name} to be used for `>=`"
                )

    @parameterized.expand(
        [
            ("nullable", True),
            ("not nullable", False),
        ]
    )
    def test_materialized_column_optimization_returns_correct_results(self, _, is_nullable) -> None:
        event_name = "mat_col_opt_eq_test"
        with materialized("events", "test_prop", create_minmax_index=True, is_nullable=is_nullable) as mat_col:
            _create_event(
                team=self.team,
                distinct_id="d1",
                event=event_name,
                properties={"test_prop": "target_value"},
            )
            _create_event(
                team=self.team,
                distinct_id="d2",
                event=event_name,
                properties={"test_prop": "other_value"},
            )
            _create_event(
                team=self.team,
                distinct_id="d3",
                event=event_name,
                properties={"test_prop": ""},
            )
            _create_event(
                team=self.team,
                distinct_id="d4",
                event=event_name,
                properties={"test_prop": "null"},
            )
            _create_event(
                team=self.team,
                distinct_id="d5",
                event=event_name,
                properties={},
            )
            _create_event(
                team=self.team,
                distinct_id="d6",
                event=event_name,
                properties={"test_prop": None},
            )

            eq_result = execute_hogql_query(
                team=self.team,
                query=f"SELECT distinct_id FROM events WHERE event = '{event_name}' AND properties.test_prop = 'target_value' ORDER BY distinct_id",
            )
            self.assertEqual(eq_result.results, [("d1",)])
            assert eq_result.clickhouse is not None
            index_name = get_minmax_index_name(mat_col.name)
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert index_name not in eq_result.clickhouse
                assert "CAST(events.properties.test_prop, 'Nullable(String)')" in eq_result.clickhouse
            else:
                assert get_index_from_explain(eq_result.clickhouse, index_name), (
                    f"Expected skip index {index_name} to be used"
                )

            neq_result = execute_hogql_query(
                team=self.team,
                query=f"SELECT distinct_id FROM events WHERE event = '{event_name}' AND properties.test_prop != 'target_value' ORDER BY distinct_id",
            )
            self.assertEqual(neq_result.results, [("d2",), ("d3",), ("d4",), ("d5",), ("d6",)])

    @parameterized.expand(
        [
            ("materialized_joined", True, PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED),
            ("materialized_on_events", True, PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS),
            ("not_materialized_joined", False, PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED),
            ("not_materialized_on_events", False, PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS),
        ]
    )
    def test_person_property_is_not_set_behavior(
        self, _name: str, is_materialized: bool, poe_mode: PersonsOnEventsMode
    ):
        """
        Test that is_not_set behaves consistently across materialized/non-materialized columns
        and different PersonsOnEventsMode settings.

        Expected behavior:
        - with_email: is_not_set=0 - property has a value
        - test_with_empty_string: is_not_set=1 for legacy materialized columns, otherwise 0
        - with_null: is_not_set=1 - null is treated as "not set"
        - without: is_not_set=1 - property doesn't exist

        the clickhouse SQL should NOT include JSON operations
        """
        self.addCleanup(cleanup_materialized_columns)

        if is_materialized:
            materialize("events", "email", table_column="person_properties")
            materialize("person", "email")

        # Generate unique IDs to avoid collision with previous test runs
        distinct_id_with_email = f"test_with_email"
        distinct_id_with_empty = f"test_with_empty_string"
        distinct_id_with_null = f"test_with_null"
        distinct_id_without = f"test_without"
        event_name = f"is_not_set_test"

        # Create four persons with different email property states:
        # 1. email set to a real value
        _create_person(
            distinct_ids=[distinct_id_with_email],
            team=self.team,
            properties={"email": "test@example.com"},
            immediate=True,
        )
        # 2. email set to empty string
        _create_person(
            distinct_ids=[distinct_id_with_empty],
            team=self.team,
            properties={"email": ""},
            immediate=True,
        )
        # 3. email set to null
        _create_person(
            distinct_ids=[distinct_id_with_null],
            team=self.team,
            properties={"email": None},
            immediate=True,
        )
        # 4. email not set at all
        _create_person(
            distinct_ids=[distinct_id_without],
            team=self.team,
            properties={},
            immediate=True,
        )

        # Create events for each person
        _create_event(team=self.team, event=event_name, distinct_id=distinct_id_with_email)
        _create_event(team=self.team, event=event_name, distinct_id=distinct_id_with_empty)
        _create_event(team=self.team, event=event_name, distinct_id=distinct_id_with_null)
        _create_event(team=self.team, event=event_name, distinct_id=distinct_id_without)
        flush_persons_and_events()

        # Build the is_not_set expression using property_to_expr
        is_not_set_expr = property_to_expr(
            {"type": "person", "key": "email", "operator": "is_not_set"},
            team=self.team,
            scope="event",
        )

        # Build the full query AST
        query_ast = ast.SelectQuery(
            select=[
                ast.Alias(alias="distinct_id", expr=ast.Field(chain=["distinct_id"])),
                ast.Alias(alias="email_value", expr=ast.Field(chain=["person", "properties", "email"])),
                ast.Alias(alias="is_not_set_result", expr=is_not_set_expr),
                ast.Alias(
                    alias="is_not_set_result_historical",
                    expr=ast.Or(
                        exprs=[
                            is_not_set_expr,
                            ast.Not(
                                expr=ast.Call(
                                    name="JSONHas",
                                    args=[ast.Field(chain=["person", "properties"]), ast.Constant(value="email")],
                                )
                            ),
                        ]
                    ),
                ),  # this is the historical behaviour for is_not_set, was removed in https://github.com/PostHog/posthog/pull/44346 but test for equivalence here
            ],
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
            where=ast.CompareOperation(
                op=ast.CompareOperationOp.Eq,
                left=ast.Field(chain=["event"]),
                right=ast.Constant(value=event_name),
            ),
            order_by=[ast.OrderExpr(expr=ast.Field(chain=["distinct_id"]))],
        )

        result = execute_hogql_query(
            team=self.team,
            query=query_ast,
            modifiers=HogQLQueryModifiers(personsOnEventsMode=poe_mode),
        )
        assert result.clickhouse

        # A legacy materialized column reads '' as NULL; the native table has none, so a read on events keeps ''.
        materialized_column_nullifies_empty_string = is_materialized and not (
            settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            and poe_mode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
        )
        expected_results = {
            (distinct_id_with_email, "test@example.com", 0, 0),
            (
                distinct_id_with_empty,
                None if materialized_column_nullifies_empty_string else "",
                1 if materialized_column_nullifies_empty_string else 0,
                1 if materialized_column_nullifies_empty_string else 0,
            ),
            (distinct_id_with_null, None, 1, 1),
            (distinct_id_without, None, 1, 1),
        }
        self.assertEqual(set(result.results), expected_results)

        # The query should never touch the json properties object if we are using the materialized column, these asserts protect against regression of the performance the bug fixed in
        # https://posthog.slack.com/archives/C09B0SSQEDA/p1767698123669229?thread_ts=1767672165.250289&cid=C09B0SSQEDA
        sql_lower = result.clickhouse.lower()
        if (
            settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            and poe_mode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
        ):
            assert "jsonextractraw" not in sql_lower
            assert "tojsonstring(events.person_properties)" not in sql_lower
        elif not settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            # JSONHas is used in calculating is_not_set_result_historical, but nowhere else
            assert sql_lower.count("jsonhas") == 1
        if is_materialized and not settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            # the materialized version should not use any JSON operation, or any other Has operation (e.g. the Array/Set function `has`)
            assert sql_lower.count("json") == 1
            assert sql_lower.count("has") == 1
            assert sql_lower.count("contains") == 0

    def test_materialized_column_ilike_uses_raw_column_for_non_nullable(self) -> None:
        # For non-nullable columns, ILIKE uses raw column directly
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop ilike '%@posthog.com%'",
                f"ilike(events.{mat_col.name}, %(hogql_val_0)s)",
                {"hogql_val_0": "%@posthog.com%"},
            )
            # should also work if wrapped with toString()
            self._test_materialized_column_comparison(
                "ilike(toString(properties.test_prop), '%@gmail.com%')",
                f"ilike(events.{mat_col.name}, %(hogql_val_0)s)",
                {"hogql_val_0": "%@gmail.com%"},
            )

    def test_materialized_column_ilike_with_tostring_uses_ngram_index_for_non_nullable(self) -> None:
        # toString() wrapper should use ngram index optimization when available
        with materialized("events", "test_prop", is_nullable=False, create_ngram_lower_index=True) as mat_col:
            self._test_materialized_column_comparison(
                "ilike(properties.test_prop, '%@gmail.com%')",
                f"like(lower(events.{mat_col.name}), lower(%(hogql_val_0)s))",
                {"hogql_val_0": "%@gmail.com%"},
            )

            # should also work if wrapped with toString()
            self._test_materialized_column_comparison(
                "ilike(toString(properties.test_prop), '%@gmail.com%')",
                f"like(lower(events.{mat_col.name}), lower(%(hogql_val_0)s))",
                {"hogql_val_0": "%@gmail.com%"},
            )

            self._test_materialized_column_comparison(
                "ilike(JSONExtractString(properties, 'test_prop'), '%@gmail.com%')",
                f"like(lower(events.{mat_col.name}), lower(%(hogql_val_0)s))",
                {"hogql_val_0": "%@gmail.com%"},
            )

    def test_materialized_column_ilike_with_tostring_not_optimized_for_numeric_property(self) -> None:
        # Numeric properties should not use the ILIKE optimization - fall back to default handling
        PropertyDefinition.objects.create(
            team=self.team,
            project=self.team.project,
            name="test_numeric_prop",
            property_type="Numeric",
            type=PropertyDefinition.Type.EVENT,
        )
        with materialized("events", "test_numeric_prop", is_nullable=False) as mat_col:
            # Direct property access: optimization skipped, PropertySwapper wraps in accurateCastOrNull
            self._test_materialized_column_comparison(
                "ilike(properties.test_numeric_prop, '%123%')",
                f"ifNull(ilike(accurateCastOrNull(nullIf(nullIf(events.{mat_col.name}, ''), 'null'), %(hogql_val_0)s), %(hogql_val_1)s), 0)",
                {"hogql_val_1": "%123%"},
            )

            # With toString() wrapper: same behavior, optimization not applied
            self._test_materialized_column_comparison(
                "ilike(toString(properties.test_numeric_prop), '%123%')",
                f"ifNull(ilike(toString(accurateCastOrNull(nullIf(nullIf(events.{mat_col.name}, ''), 'null'), %(hogql_val_0)s)), %(hogql_val_1)s), 0)",
                {"hogql_val_1": "%123%"},
            )

    def test_materialized_column_not_ilike_uses_raw_column_for_non_nullable(self) -> None:
        # For non-nullable columns, NOT ILIKE uses raw column directly
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop not ilike '%@posthog.com%'",
                f"notILike(events.{mat_col.name}, %(hogql_val_0)s)",
                {"hogql_val_0": "%@posthog.com%"},
            )

    def test_materialized_column_ilike_bails_out_for_sentinel_pattern_on_non_nullable(self) -> None:
        # For non-nullable columns, patterns that could match sentinel values bail out
        # of the optimization and let the normal code path handle it with proper nullif wrapping
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop ilike '%null%'",
                f"ifNull(ilike(nullIf(nullIf(events.{mat_col.name}, ''), 'null'), %(hogql_val_0)s), 0)",
                {"hogql_val_0": "%null%"},
            )
            self._test_materialized_column_comparison(
                "properties.test_prop ilike '%NULL%'",
                f"ifNull(ilike(nullIf(nullIf(events.{mat_col.name}, ''), 'null'), %(hogql_val_0)s), 0)",
                {"hogql_val_0": "%NULL%"},
            )

    def test_materialized_column_like_uses_raw_column_for_non_nullable(self) -> None:
        # For non-nullable columns, LIKE uses raw column directly
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop like '%@posthog.com%'",
                f"like(events.{mat_col.name}, %(hogql_val_0)s)",
                {"hogql_val_0": "%@posthog.com%"},
            )

    def test_materialized_column_not_like_uses_raw_column_for_non_nullable(self) -> None:
        # For non-nullable columns, NOT LIKE uses raw column directly
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop not like '%@posthog.com%'",
                f"notLike(events.{mat_col.name}, %(hogql_val_0)s)",
                {"hogql_val_0": "%@posthog.com%"},
            )

    def test_materialized_column_like_case_sensitivity(self) -> None:
        # LIKE is case-sensitive, so %NULL% doesn't match lowercase "null" sentinel
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop like '%NULL%'",
                f"like(events.{mat_col.name}, %(hogql_val_0)s)",
                {"hogql_val_0": "%NULL%"},
            )

    def test_materialized_column_like_bails_out_for_sentinel_pattern_on_non_nullable(self) -> None:
        # For non-nullable columns, %null% bails out of optimization
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop like '%null%'",
                f"ifNull(like(nullIf(nullIf(events.{mat_col.name}, ''), 'null'), %(hogql_val_0)s), 0)",
                {"hogql_val_0": "%null%"},
            )

    def test_materialized_column_in_uses_raw_column_for_non_nullable(self) -> None:
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop in ('value1', 'value2')",
                f"has([%(hogql_val_0)s, %(hogql_val_1)s], events.{mat_col.name})",
                {"hogql_val_0": "value1", "hogql_val_1": "value2"},
            )

    def test_materialized_column_not_in_uses_raw_column_for_non_nullable(self) -> None:
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop not in ('value1', 'value2')",
                f"notIn(events.{mat_col.name}, tuple(%(hogql_val_0)s, %(hogql_val_1)s))",
                {"hogql_val_0": "value1", "hogql_val_1": "value2"},
            )

    def test_materialized_column_in_bails_out_for_sentinel_value_on_non_nullable(self) -> None:
        # When sentinel values are present, we bail out and let default handling apply nullIf wrapping
        # Note: default IN handling does not add ifNull wrapper (unlike Eq/Like)
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop in ('null', 'value2')",
                f"in(nullIf(nullIf(events.{mat_col.name}, ''), 'null'), tuple(%(hogql_val_0)s, %(hogql_val_1)s))",
                {"hogql_val_0": "null", "hogql_val_1": "value2"},
            )
            self._test_materialized_column_comparison(
                "properties.test_prop in ('', 'value2')",
                f"in(nullIf(nullIf(events.{mat_col.name}, ''), 'null'), tuple(%(hogql_val_0)s, %(hogql_val_1)s))",
                {"hogql_val_0": "", "hogql_val_1": "value2"},
            )

    def test_materialized_column_in_nullable(self) -> None:
        with materialized("events", "test_prop", is_nullable=True) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop in ('value1', 'value2')",
                f"and(has([%(hogql_val_0)s, %(hogql_val_1)s], events.{mat_col.name}), isNotNull(events.{mat_col.name}))",
                {"hogql_val_0": "value1", "hogql_val_1": "value2"},
            )

    def test_materialized_column_not_in_nullable(self) -> None:
        with materialized("events", "test_prop", is_nullable=True) as mat_col:
            self._test_materialized_column_comparison(
                "properties.test_prop not in ('value1', 'value2')",
                f"ifNull(notIn(events.{mat_col.name}, tuple(%(hogql_val_0)s, %(hogql_val_1)s)), 1)",
                {"hogql_val_0": "value1", "hogql_val_1": "value2"},
            )

    def test_materialized_column_lower_in_uses_bloom_filter_lower_index_non_nullable(self) -> None:
        # lower(property) IN (...) is rewritten to has([...], lower(column)) so it can hit a bloom_filter_lower index
        with materialized("events", "test_prop", is_nullable=False, create_bloom_filter_lower_index=True) as mat_col:
            self._test_materialized_column_comparison(
                "lower(properties.test_prop) in ('value1', 'value2')",
                f"has([%(hogql_val_0)s, %(hogql_val_1)s], lower(events.{mat_col.name}))",
                {"hogql_val_0": "value1", "hogql_val_1": "value2"},
            )

    def test_materialized_column_lower_not_in_uses_bloom_filter_lower_index_non_nullable(self) -> None:
        with materialized("events", "test_prop", is_nullable=False, create_bloom_filter_lower_index=True) as mat_col:
            self._test_materialized_column_comparison(
                "lower(properties.test_prop) not in ('value1', 'value2')",
                f"notIn(lower(events.{mat_col.name}), tuple(%(hogql_val_0)s, %(hogql_val_1)s))",
                {"hogql_val_0": "value1", "hogql_val_1": "value2"},
            )

    def test_materialized_column_lower_in_uses_bloom_filter_lower_index_nullable(self) -> None:
        # The index is built on lower(coalesce(column, '')) so the printed expression must match it exactly
        with materialized("events", "test_prop", is_nullable=True, create_bloom_filter_lower_index=True) as mat_col:
            self._test_materialized_column_comparison(
                "lower(properties.test_prop) in ('value1', 'value2')",
                f"has([%(hogql_val_0)s, %(hogql_val_1)s], lower(coalesce(events.{mat_col.name}, '')))",
                {"hogql_val_0": "value1", "hogql_val_1": "value2"},
            )

    def test_materialized_column_lower_not_in_nullable(self) -> None:
        with materialized("events", "test_prop", is_nullable=True, create_bloom_filter_lower_index=True) as mat_col:
            self._test_materialized_column_comparison(
                "lower(properties.test_prop) not in ('value1', 'value2')",
                f"notIn(lower(coalesce(events.{mat_col.name}, '')), tuple(%(hogql_val_0)s, %(hogql_val_1)s))",
                {"hogql_val_0": "value1", "hogql_val_1": "value2"},
            )

    def test_materialized_column_lower_in_matches_case_insensitive_lower_call(self) -> None:
        # HogQL `lower` is case-insensitive, so `LOWER(...)` must still hit the optimization
        with materialized("events", "test_prop", is_nullable=False, create_bloom_filter_lower_index=True) as mat_col:
            self._test_materialized_column_comparison(
                "LOWER(properties.test_prop) in ('value1', 'value2')",
                f"has([%(hogql_val_0)s, %(hogql_val_1)s], lower(events.{mat_col.name}))",
                {"hogql_val_0": "value1", "hogql_val_1": "value2"},
            )

    def test_materialized_column_lower_in_uses_ngram_lower_index(self) -> None:
        # An ngram_lower index also serves IN lookups, so the rewrite fires for it too
        with materialized("events", "test_prop", is_nullable=False, create_ngram_lower_index=True) as mat_col:
            self._test_materialized_column_comparison(
                "lower(properties.test_prop) in ('value1', 'value2')",
                f"has([%(hogql_val_0)s, %(hogql_val_1)s], lower(events.{mat_col.name}))",
                {"hogql_val_0": "value1", "hogql_val_1": "value2"},
            )

    def test_materialized_column_lower_in_not_optimized_without_a_lower_index(self) -> None:
        # Without a bloom_filter_lower or ngram_lower index there's nothing to hit - leave the generic path
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            printed = self._expr("lower(properties.test_prop) in ('value1', 'value2')")
            assert "has(" not in printed, printed
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert mat_col.name not in printed
                assert self._json_dynamic_property_expr("test_prop") in printed
            else:
                assert mat_col.name in printed

    def test_materialized_column_lower_in_bails_out_for_sentinel_value(self) -> None:
        # '' and 'null' are NULL sentinels for non-nullable columns - bail so the generic path stays correct
        with materialized("events", "test_prop", is_nullable=False, create_bloom_filter_lower_index=True):
            assert "has(" not in self._expr("lower(properties.test_prop) in ('null', 'value2')")
            assert "has(" not in self._expr("lower(properties.test_prop) in ('', 'value2')")

    def test_materialized_column_lower_in_sentinels_for_nullable(self) -> None:
        # Nullable columns only alias NULL to '' (via coalesce); 'null' is a real value, so it still optimizes
        with materialized("events", "test_prop", is_nullable=True, create_bloom_filter_lower_index=True) as mat_col:
            self._test_materialized_column_comparison(
                "lower(properties.test_prop) in ('null', 'value2')",
                f"has([%(hogql_val_0)s, %(hogql_val_1)s], lower(coalesce(events.{mat_col.name}, '')))",
                {"hogql_val_0": "null", "hogql_val_1": "value2"},
            )
            assert "has(" not in self._expr("lower(properties.test_prop) in ('', 'value2')")

    def test_force_data_skipping_indices_works_with_simple_equality(self) -> None:
        event_name = "mat_col_opt_force_index_test"
        with materialized("events", "test_prop", is_nullable=False, create_bloom_filter_index=True) as mat_col:
            _create_event(team=self.team, distinct_id="test", event=event_name, properties={"test_prop": "foo"})

            index_name = get_bloom_filter_index_name(mat_col.name)
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                with pytest.raises(Exception) as exc_info:
                    execute_hogql_query(
                        team=self.team,
                        query="SELECT distinct_id FROM events WHERE properties.test_prop = 'foo'",
                        modifiers=HogQLQueryModifiers(
                            materializationMode=MaterializationMode.AUTO,
                            forceClickhouseDataSkippingIndexes=[index_name],
                        ),
                    )
                assert "index" in str(exc_info.value).lower()
                return

            result = execute_hogql_query(
                team=self.team,
                query=f"SELECT distinct_id FROM events WHERE event = '{event_name}' AND properties.test_prop = 'foo'",
                modifiers=HogQLQueryModifiers(
                    materializationMode=MaterializationMode.AUTO,
                    forceClickhouseDataSkippingIndexes=[index_name],
                ),
            )

            assert result.results == [("test",)]
            assert result.clickhouse
            assert f"force_data_skipping_indices='{index_name}'" in result.clickhouse

    def test_force_data_skipping_indices_fails_when_index_cannot_be_used(self) -> None:
        with materialized("events", "test_prop", is_nullable=False, create_bloom_filter_index=True) as mat_col:
            _create_event(team=self.team, distinct_id="test", event="test", properties={"test_prop": "foo"})

            index_name = get_bloom_filter_index_name(mat_col.name)
            with pytest.raises(Exception) as exc_info:
                execute_hogql_query(
                    team=self.team,
                    query="SELECT distinct_id FROM events WHERE concat(properties.test_prop, '') = 'foo'",
                    modifiers=HogQLQueryModifiers(
                        materializationMode=MaterializationMode.AUTO,
                        forceClickhouseDataSkippingIndexes=[index_name],
                    ),
                )

            assert "index" in str(exc_info.value).lower()

    def test_lower_in_optimization_on_persons(self) -> None:
        # The persons table hides the property filter in a subquery; the helper extracts it (see its docstring)
        with materialized("person", "email", is_nullable=True, create_bloom_filter_lower_index=True) as mat_col:
            _create_person(
                distinct_ids=["p_foo"], team=self.team, properties={"email": "Foo@Example.com"}, immediate=True
            )
            _create_person(
                distinct_ids=["p_bar"], team=self.team, properties={"email": "bar@example.com"}, immediate=True
            )
            _create_person(
                distinct_ids=["p_other"], team=self.team, properties={"email": "other@example.com"}, immediate=True
            )

            result = execute_hogql_query(
                team=self.team,
                query="SELECT id, properties.email FROM persons "
                "WHERE lower(properties.email) IN {emails} ORDER BY properties.email",
                placeholders={"emails": ast.Constant(value=["foo@example.com", "bar@example.com"])},
                modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.AUTO),
            )
            # Correctness: case-insensitive match through the deduplication subquery
            assert {email for (_id, email) in result.results} == {"Foo@Example.com", "bar@example.com"}
            assert result.clickhouse

            # Index usage: EXPLAIN the person-filter subquery from the SQL that actually ran.
            subquery = get_inner_person_subquery_clickhouse_sql(result.clickhouse)
            index_name = get_bloom_filter_lower_index_name(mat_col.name)
            index_info = get_index_from_explain(subquery, index_name)
            assert index_info is not None, (
                f"Expected skip index {index_name} to be used in the persons filter subquery:\n{subquery}"
            )

    def test_lower_in_uses_bloom_filter_lower_index_on_events(self) -> None:
        # Events are a single direct scan, so EXPLAIN of the executed query exposes the skip index directly
        event_name = "mat_col_lower_bloom_events_test"
        with materialized("events", "email", is_nullable=True, create_bloom_filter_lower_index=True) as mat_col:
            _create_event(team=self.team, distinct_id="u1", event=event_name, properties={"email": "Foo@Example.com"})

            result = execute_hogql_query(
                team=self.team,
                query="SELECT count() FROM events WHERE event = {event} AND lower(properties.email) IN {emails}",
                placeholders={
                    "event": ast.Constant(value=event_name),
                    "emails": ast.Constant(value=["foo@example.com", "bar@example.com"]),
                },
                modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.AUTO),
            )
            assert result.results == [(1,)]
            assert result.clickhouse

            index_name = get_bloom_filter_lower_index_name(mat_col.name)
            index_info = get_index_from_explain(result.clickhouse, index_name)
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert index_info is None
                assert "events.properties.email" in result.clickhouse
                assert mat_col.name not in result.clickhouse
            else:
                assert index_info is not None, (
                    f"Expected skip index {index_name} to be used in EXPLAIN output for:\n{result.clickhouse}"
                )

    def test_lower_in_uses_ngram_lower_index_on_events(self) -> None:
        # The rewrite must also let an ngram_lower index serve the IN lookup end to end.
        event_name = "mat_col_lower_ngram_events_test"
        with materialized("events", "email", is_nullable=True, create_ngram_lower_index=True) as mat_col:
            _create_event(team=self.team, distinct_id="u1", event=event_name, properties={"email": "Foo@Example.com"})

            result = execute_hogql_query(
                team=self.team,
                query="SELECT count() FROM events WHERE event = {event} AND lower(properties.email) IN {emails}",
                placeholders={
                    "event": ast.Constant(value=event_name),
                    "emails": ast.Constant(value=["foo@example.com", "bar@example.com"]),
                },
                modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.AUTO),
            )
            assert result.results == [(1,)]
            assert result.clickhouse

            index_name = get_ngram_lower_index_name(mat_col.name)
            index_info = get_index_from_explain(result.clickhouse, index_name)
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert index_info is None
                assert "events.properties.email" in result.clickhouse
                assert mat_col.name not in result.clickhouse
            else:
                assert index_info is not None, (
                    f"Expected skip index {index_name} to be used in EXPLAIN output for:\n{result.clickhouse}"
                )

    @parameterized.expand(
        [
            ("no_mat_col", None, False),
            ("nullable_mat_col", True, False),
            ("non_nullable_mat_col", False, False),
            ("nullable_mat_col_with_ngram_lower", True, True),
            ("non_nullable_mat_col_with_ngram_lower", False, True),
        ]
    )
    def test_ilike_and_not_ilike_optimization_gives_correct_results(
        self, _, is_nullable, create_ngram_lower_index
    ) -> None:
        event_name = "mat_col_opt_ilike_test"
        if is_nullable is not None:
            mat_col = materialize(
                "events", "test_prop", is_nullable=is_nullable, create_ngram_lower_index=create_ngram_lower_index
            )
            self.addCleanup(cleanup_materialized_columns)
        else:
            mat_col = None

        # do multiple test cases per test run, as setup and teardown are a bit slow
        cases: set[str] = {
            "hello@posthog.com",
            "Hello@PostHog.com",
            "other_value",
            "null",
            "NULL",
            "'null'",
            "contains null in the middle",
            "null@posthog.com",
            "",
            "None",  # Store None (i.e. actual NULL value) as a string, because we can't have a NULL distinct_id and it makes things easier
        }

        # Map of patterns to (ilike_expected, ilike_expected_if_non_nullable) - can use ilike_expected_if_non_nullable=None to fall back to ilike_expected.
        # Note that non-nullable mat columns treat the '' and 'null' values as NULL, this is a bug/"feature" in non-nullable mat columns, not in our optimization.
        # In this case we bail out of our optimization and fall back to default NULL handling/wrapping.
        # It'd be a good thing to fix this! And remove these special-cases from the tests! but my top priority was making sure that I didn't change any behavior.
        patterns_and_expected = {
            "%@posthog.com": ({"hello@posthog.com", "Hello@PostHog.com", "null@posthog.com"}, None),
            "hello@posthog.com": ({"hello@posthog.com", "Hello@PostHog.com"}, None),
            "%null%": (
                {"null", "NULL", "'null'", "null@posthog.com", "contains null in the middle"},
                {"NULL", "'null'", "null@posthog.com", "contains null in the middle"},
            ),
            "%": (
                {
                    "",
                    "hello@posthog.com",
                    "Hello@PostHog.com",
                    "other_value",
                    "null",
                    "NULL",
                    "'null'",
                    "contains null in the middle",
                    "null@posthog.com",
                },
                {
                    "hello@posthog.com",
                    "Hello@PostHog.com",
                    "other_value",
                    "NULL",
                    "'null'",
                    "contains null in the middle",
                    "null@posthog.com",
                },
            ),
            "": ({""}, set()),
            "None": ({"None"}, {"None", "", "null"}),
        }

        for case in cases:
            _create_event(
                team=self.team,
                distinct_id=case,
                event=event_name,
                properties={"test_prop": case if case != "None" else None},
            )
        flush_persons_and_events()

        for pattern, (ilike_expected, ilike_expected_if_non_nullable) in patterns_and_expected.items():
            if (
                ilike_expected_if_non_nullable is not None
                and (is_nullable is False)
                and not settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            ):
                ilike_expected = ilike_expected_if_non_nullable
            pattern_expr = ast.Constant(value=pattern if pattern != "None" else None)
            ilike_result = execute_hogql_query(
                team=self.team,
                query="SELECT distinct_id FROM events WHERE event = {event} AND ilike(properties.test_prop, {pattern}) ORDER BY distinct_id",
                placeholders={"pattern": pattern_expr, "event": ast.Constant(value=event_name)},
            )
            ilike_matches = {d for (d,) in ilike_result.results}
            assert ilike_matches == ilike_expected, "ilike " + str(pattern)

            if mat_col and not settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert ilike_result.clickhouse
                # we can only ever use the index if it exists, pattern was not NULL, and we didn't need to bail out of the optimisation
                should_use_index = (
                    create_ngram_lower_index
                    and pattern != "None"
                    and (is_nullable or (ilike_expected_if_non_nullable is None))
                )
                did_use_index = bool(
                    get_index_from_explain(ilike_result.clickhouse, get_ngram_lower_index_name(mat_col.name))
                )
                assert should_use_index == did_use_index

            not_ilike_expected = cases.difference(ilike_expected)
            not_ilike_result = execute_hogql_query(
                team=self.team,
                query="SELECT distinct_id FROM events WHERE event = {event} AND notILike(properties.test_prop, {pattern}) ORDER BY distinct_id",
                placeholders={"pattern": pattern_expr, "event": ast.Constant(value=event_name)},
            )
            not_ilike_matches = {d for (d,) in not_ilike_result.results}
            assert not_ilike_matches == not_ilike_expected, "not_ilike " + str(pattern)
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA and mat_col:
                assert not_ilike_result.clickhouse
                assert mat_col.name not in not_ilike_result.clickhouse

    @parameterized.expand(
        [
            ("no_mat_col", None, False),
            ("nullable_mat_col", True, False),
            ("non_nullable_mat_col", False, False),
            ("nullable_mat_col_with_bloom_filter", True, True),
            ("non_nullable_mat_col_with_bloom_filter", False, True),
        ]
    )
    def test_in_and_not_in_optimization_gives_correct_results(self, _, is_nullable, create_bloom_filter_index) -> None:
        event_name = "mat_col_opt_in_test"
        if is_nullable is not None:
            mat_col = materialize(
                "events", "test_prop", is_nullable=is_nullable, create_bloom_filter_index=create_bloom_filter_index
            )
            self.addCleanup(cleanup_materialized_columns)
        else:
            mat_col = None

        cases: set[str] = {
            "hello@posthog.com",
            "Hello@PostHog.com",
            "other_value",
            "null",
            "NULL",
            "'null'",
            "contains null in the middle",
            "null@posthog.com",
            "",
            "None",
        }

        # Map of IN values to (in_expected, in_expected_if_non_nullable). If in_expected_if_non_nullable is None, use in_expected.
        # Non-nullable mat columns treat '' and 'null' values as NULL.
        in_values_and_expected: dict[tuple[str, ...], tuple[set[str], set[str] | None]] = {
            ("hello@posthog.com",): ({"hello@posthog.com"}, None),
            ("hello@posthog.com", "other_value"): ({"hello@posthog.com", "other_value"}, None),
            ("null",): ({"null"}, set()),
            ("NULL",): ({"NULL"}, None),
            ("null", "NULL"): ({"null", "NULL"}, {"NULL"}),
            ("",): ({""}, set()),
            ("hello@posthog.com", "null"): ({"hello@posthog.com", "null"}, {"hello@posthog.com"}),
            ("hello@posthog.com", ""): ({"hello@posthog.com", ""}, {"hello@posthog.com"}),
        }

        for case in cases:
            _create_event(
                team=self.team,
                distinct_id=case,
                event=event_name,
                properties={"test_prop": case if case != "None" else None},
            )

        for in_values, (in_expected, in_expected_if_non_nullable) in in_values_and_expected.items():
            if (
                in_expected_if_non_nullable is not None
                and (is_nullable is False)
                and not settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            ):
                in_expected = in_expected_if_non_nullable

            in_values_exprs: list[ast.Expr] = [ast.Constant(value=v) for v in in_values]
            in_tuple = ast.Tuple(exprs=in_values_exprs)

            in_result = execute_hogql_query(
                team=self.team,
                query="SELECT distinct_id FROM events WHERE event = {event} AND properties.test_prop IN {in_values} ORDER BY distinct_id",
                placeholders={"in_values": in_tuple, "event": ast.Constant(value=event_name)},
            )
            in_matches = {d for (d,) in in_result.results}
            assert in_matches == in_expected, f"IN {in_values}"

            if mat_col and not settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert in_result.clickhouse
                # We can use the bloom filter index if it exists and we didn't need to bail out of the optimisation
                contains_sentinel = any(v in ("", "null") for v in in_values)
                should_use_index = create_bloom_filter_index and (is_nullable or not contains_sentinel)
                index_name = get_bloom_filter_index_name(mat_col.name)
                index_info = get_index_from_explain(in_result.clickhouse, index_name)
                did_use_index = bool(index_info)
                assert should_use_index == did_use_index, f"IN {in_values}: expected index use={should_use_index}"

            not_in_expected = cases.difference(in_expected)
            not_in_result = execute_hogql_query(
                team=self.team,
                query="SELECT distinct_id FROM events WHERE event = {event} AND properties.test_prop NOT IN {in_values} ORDER BY distinct_id",
                placeholders={"in_values": in_tuple, "event": ast.Constant(value=event_name)},
            )
            not_in_matches = {d for (d,) in not_in_result.results}
            assert not_in_matches == not_in_expected, f"NOT IN {in_values}"
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA and mat_col:
                assert not_in_result.clickhouse
                assert mat_col.name not in not_in_result.clickhouse

    @parameterized.expand([("nullable", True), ("non_nullable", False)])
    def test_lower_in_optimization_handles_null_and_sentinel_rows(self, _, is_nullable) -> None:
        # The rewrite must stay correct for NULL/missing, empty-string, and literal-"null" property rows
        event_name = "mat_col_opt_lower_in_test"
        with materialized(
            "events", "test_prop", is_nullable=is_nullable, create_bloom_filter_lower_index=True
        ) as mat_col:
            events: list[tuple[str, dict]] = [
                ("mixed_case", {"test_prop": "Hello@PostHog.com"}),
                ("lower_case", {"test_prop": "hello@posthog.com"}),
                ("other", {"test_prop": "OTHER"}),
                ("literal_null_str", {"test_prop": "null"}),
                ("empty_str", {"test_prop": ""}),
                ("missing_key", {}),
                ("json_null", {"test_prop": None}),
            ]
            for distinct_id, properties in events:
                _create_event(team=self.team, distinct_id=distinct_id, event=event_name, properties=properties)
            all_ids = {distinct_id for distinct_id, _ in events}

            def run(op: str) -> tuple[set[str], str]:
                result = execute_hogql_query(
                    team=self.team,
                    query=(
                        f"SELECT distinct_id FROM events "
                        f"WHERE event = '{event_name}' AND lower(properties.test_prop) {op} ('hello@posthog.com') ORDER BY distinct_id"
                    ),
                    modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.AUTO),
                )
                assert result.clickhouse
                return {d for (d,) in result.results}, result.clickhouse

            # Case-insensitive IN: matches the mixed-case and already-lowercase rows, nothing else.
            in_matches, in_sql = run("IN")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert mat_col.name not in in_sql
            else:
                assert "has(" in in_sql, f"expected the bloom_filter_lower rewrite to fire: {in_sql}"
            assert in_matches == {"mixed_case", "lower_case"}

            # NOT IN returns the exact complement, including the NULL / missing / empty-string rows.
            not_in_matches, _ = run("NOT IN")
            assert not_in_matches == all_ids - {"mixed_case", "lower_case"}

    def test_recursive_cte_raises(self):
        query = """
        WITH RECURSIVE cte AS (
            SELECT 1 AS n
            UNION ALL
            SELECT n + 1 FROM cte WHERE n < 5
        )
        SELECT * FROM cte;
        """
        with self.assertRaises(ImpossibleASTError):
            execute_hogql_query(team=self.team, query=query)

    def test_jsonextractstring_rewrite_emits_mat_column(self) -> None:
        with materialized("events", "test_prop", is_nullable=False) as mat_col:
            printed = self._expr("JSONExtractString(properties, 'test_prop')")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert "events.properties.test_prop" in printed, printed
                assert "JSONExtractString(ifNull(" not in printed, printed
                assert mat_col.name not in printed
            else:
                assert printed == f"nullIf(nullIf(events.{mat_col.name}, ''), 'null')"

    @patch("posthog.clickhouse.materialized_columns.get_enabled_materialized_columns_by_table")
    def test_jsonextractstring_not_rewritten_for_non_string_mat_column(self, mock_matcols_by_table) -> None:
        from ee.clickhouse.materialized_columns.columns import MaterializedColumn, MaterializedColumnDetails

        # JSONExtractString has string semantics, so a numeric-typed materialized column must not be
        # substituted for it — that would emit a bare Float64 column where a string is expected.
        mat_col = MaterializedColumn(
            name="mat_numeric_prop",
            details=MaterializedColumnDetails(
                table_column="properties", property_name="numeric_prop", is_disabled=False
            ),
            is_nullable=True,
            column_type="Nullable(Float64)",
            has_minmax_index=True,
        )
        mock_matcols_by_table.return_value = {"events": {("numeric_prop", "properties"): mat_col}}
        printed = self._expr("JSONExtractString(properties, 'numeric_prop')")

        assert "mat_numeric_prop" not in printed
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert "events.properties.numeric_prop" in printed, printed
            assert "JSONExtractString(ifNull(" not in printed, printed
        else:
            assert "JSONExtractString(events.properties" in printed


class TestSessionIdUuidOptimization(ClickhouseTestMixin, APIBaseTest):
    SESSION_UUID_1 = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    SESSION_UUID_2 = "b2c3d4e5-f6a7-8901-bcde-f12345678901"

    def setUp(self):
        super().setUp()
        _create_person(distinct_ids=["user1"], team_id=self.team.pk)
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="user1",
            properties={
                "$session_id": self.SESSION_UUID_1,
                "$window_id": "window1",
                "$group_0": "group1",
                "color": "blue",
            },
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="user1",
            properties={"$session_id": self.SESSION_UUID_2, "color": "red"},
        )
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="user1",
            properties={"$session_id": "not-a-uuid", "color": "green"},
        )

    @parameterized.expand(
        [
            (
                "eq_direct_field",
                "SELECT properties.color FROM events WHERE $session_id = '{session_uuid_1}' ORDER BY properties.color",
                [("blue",)],
            ),
            (
                "eq_property_access",
                "SELECT properties.color FROM events WHERE properties.$session_id = '{session_uuid_1}' ORDER BY properties.color",
                [("blue",)],
            ),
            (
                "neq_direct_field",
                "SELECT properties.color FROM events WHERE $session_id != '{session_uuid_1}' AND $session_id = '{session_uuid_2}' ORDER BY properties.color",
                [("red",)],
            ),
            (
                "in_operation",
                "SELECT properties.color FROM events WHERE $session_id IN ('{session_uuid_1}', '{session_uuid_2}') ORDER BY properties.color",
                [("blue",), ("red",)],
            ),
            (
                "not_in_operation",
                "SELECT properties.color FROM events WHERE $session_id NOT IN ('{session_uuid_1}') AND $session_id = '{session_uuid_2}' ORDER BY properties.color",
                [("red",)],
            ),
            (
                "aggregate_aliases",
                "SELECT argMin(e.$session_id, timestamp) AS $session_id, "
                "argMin(e.$window_id, timestamp) AS $window_id, argMin(e.$group_0, timestamp) AS $group_0, "
                "argMin(e.$session_id_uuid, timestamp) AS $session_id_uuid FROM events AS e WHERE properties.color = 'blue'",
                [(SESSION_UUID_1, "window1", "group1", UUID(SESSION_UUID_1).int)],
            ),
        ]
    )
    def test_session_id_uuid_query(self, _name, query_template, expected):
        query = query_template.format(session_uuid_1=self.SESSION_UUID_1, session_uuid_2=self.SESSION_UUID_2)
        response = execute_hogql_query(team=self.team, query=query)
        self.assertEqual(response.results, expected)

    # Remove xfail when we add a minmax index on $session_id_uuid (see events table in posthog/models/event/sql.py)
    # see https://posthog.slack.com/archives/C076R4753Q8/p1772027599338529
    @pytest.mark.xfail(strict=True, reason="No minmax index on $session_id_uuid yet")
    def test_session_id_uuid_uses_minmax_index(self):
        query = f"SELECT properties.color FROM events WHERE $session_id = '{self.SESSION_UUID_1}'"
        response = execute_hogql_query(team=self.team, query=query)
        assert response.clickhouse is not None
        index_info = get_index_from_explain(response.clickhouse, "minmax_$session_id_uuid")
        assert index_info, "Expected minmax_$session_id_uuid skip index to be used"


class TestPrinted(APIBaseTest):
    def test_can_call_parametric_function(self):
        query = parse_select("SELECT arrayReduce('sum', [1, 2, 3])")
        query_response = execute_hogql_query(
            team=self.team,
            query=query,
        )
        assert query_response.results == [(6,)]
