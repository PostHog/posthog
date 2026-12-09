import json
from datetime import UTC, date, datetime
from itertools import count
from typing import Any, ClassVar, Optional, cast
from uuid import UUID

import pytest
import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.schema import HogQLQueryModifiers, PersonsOnEventsMode

import posthog.hogql.resolver_utils as resolver_utils
from posthog.hogql import ast
from posthog.hogql.compilation import COMPILATION_TIMEOUT_SECONDS
from posthog.hogql.constants import MAX_SELECT_RETURNED_ROWS, HogQLDialect
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import (
    DateTimeDatabaseField,
    ExpressionField,
    FieldTraverser,
    IntegerDatabaseField,
    SavedQuery,
    StringDatabaseField,
    StringJSONDatabaseField,
    Table,
    TableNode,
    UUIDDatabaseField,
)
from posthog.hogql.database.schema.events import EventsTable
from posthog.hogql.database.schema.persons import PersonsTable
from posthog.hogql.errors import QueryError, ResolutionCycleError, ResolutionDepthExceededError, TransientQueryError
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast, print_prepared_ast
from posthog.hogql.resolver import ResolutionError, Resolver, resolve_types
from posthog.hogql.resolver_utils import extract_base_table_types, lookup_field_by_name
from posthog.hogql.test.utils import pretty_dataclasses
from posthog.hogql.visitor import clone_expr


def _doubled_alias_chain(root: str, depth: int, group_by: str) -> str:
    """A select list where each alias names the previous one twice, so a pass that expands every reference doubles
    its work at every link."""
    columns = [f"{root} AS e0"] + [f"tuple(e{i - 1}, e{i - 1}) AS e{i}" for i in range(1, depth + 1)]
    return f"SELECT {', '.join(columns)}, count() FROM events GROUP BY {group_by}"


class TestSavedViewBounds(SimpleTestCase):
    def _context(self, views: dict[str, str]) -> HogQLContext:
        database = Database()
        database.tables.merge_with(
            TableNode(
                children={
                    name: TableNode(
                        name=name,
                        table=SavedQuery(id=name, name=name, query=query, fields={"x": IntegerDatabaseField(name="x")}),
                    )
                    for name, query in views.items()
                }
            )
        )
        return HogQLContext(database=database, enable_select_queries=True)

    @parameterized.expand(
        [
            ("direct", {"first": "select * from first"}),
            ("indirect", {"first": "select * from second", "second": "select * from first"}),
            ("union", {"first": "select 1 union all select * from first"}),
        ]
    )
    def test_rejects_cycles(self, _name: str, views: dict[str, str]) -> None:
        with self.assertRaisesRegex(ResolutionCycleError, "Circular dependency"):
            resolve_types(parse_select("select * from first"), self._context(views), "hogql")

    @parameterized.expand(
        [
            ("sibling", "select a.x from leaf a join leaf b on a.x = b.x", "select 1 as x"),
            ("union", "select a.x from leaf a join leaf b on a.x = b.x", "select 1 as x union all select 2 as x"),
            ("shadow", "select * from leaf", "with leaf as (select 1 as x) select * from leaf"),
        ]
    )
    def test_repeated_views_are_not_cycles_or_nested_depth(self, _name: str, query: str, body: str) -> None:
        with patch("posthog.hogql.resolver.MAX_VIEW_DEPTH", 1):
            resolved = resolve_types(parse_select(query), self._context({"leaf": body}), "hogql")
        self.assertIsNotNone(resolved.type)

    @parameterized.expand([("default", False), ("direct_resolver", True)])
    def test_repeated_expansions_share_a_limit(self, _name: str, direct: bool) -> None:
        views = {"leaf": "select 1 as x"}
        previous = "leaf"
        for name in ("middle", "top"):
            views[name] = f"select a.x from {previous} a join {previous} b on a.x = b.x"
            previous = name
        context = self._context(views)
        with patch("posthog.hogql.compilation.MAX_VIEW_EXPANSIONS", 6):
            with self.assertRaisesRegex(QueryError, "6 saved view expansions"):
                if direct:
                    Resolver(context, "hogql").visit(parse_select("select * from top"))
                else:
                    resolve_types(parse_select("select * from top"), context, "hogql")
        with patch("posthog.hogql.compilation.MAX_VIEW_EXPANSIONS", 7):
            self.assertIsNotNone(resolve_types(parse_select("select * from top"), context, "hogql").type)

    def test_nested_depth_is_bounded(self) -> None:
        context = self._context({"first": "select * from second", "second": "select 1"})
        with patch("posthog.hogql.resolver.MAX_VIEW_DEPTH", 1):
            with self.assertRaisesRegex(ResolutionDepthExceededError, "1 nested saved views"):
                resolve_types(parse_select("select * from first"), context, "hogql")

    def test_repeated_views_share_sql_size_budget(self) -> None:
        body = "select '✓' as x"
        context = self._context({"leaf": body})
        with patch("posthog.hogql.compilation.MAX_EXPANDED_VIEW_SQL_BYTES", len(body.encode("utf-8"))):
            self.assertIsNotNone(resolve_types(parse_select("select * from leaf"), context, "hogql").type)
            with self.assertRaisesRegex(QueryError, "SQL expansion size limit"):
                resolve_types(parse_select("select a.x from leaf a cross join leaf b"), context, "hogql")

    def test_preparation_and_nested_resolvers_share_expansion_budget(self) -> None:
        context = self._context({"leaf": "select 1 as x"})

        def resolve_another_view(node: ast.SelectQuery | ast.SelectSetQuery) -> ast.SelectQuery | ast.SelectSetQuery:
            resolve_types(parse_select("select * from leaf"), context, "hogql")
            return node

        with patch("posthog.hogql.compilation.MAX_VIEW_EXPANSIONS", 1):
            with self.assertRaisesRegex(QueryError, "1 saved view expansions"):
                prepare_and_print_ast(
                    parse_select("select * from leaf"),
                    context,
                    "hogql",
                    prepared_ast_transform=resolve_another_view,
                )

    def test_printing_uses_preparation_deadline_and_next_query_gets_fresh_budget(self) -> None:
        context = self._context({})
        with patch("posthog.hogql.compilation.time.monotonic", return_value=0.0) as clock:

            def advance_clock(node: ast.SelectQuery | ast.SelectSetQuery) -> ast.SelectQuery | ast.SelectSetQuery:
                clock.return_value = COMPILATION_TIMEOUT_SECONDS + 1
                return node

            with self.assertRaisesRegex(TransientQueryError, "compilation exceeded its time limit"):
                prepare_and_print_ast(parse_select("select 1"), context, "hogql", prepared_ast_transform=advance_clock)
            sql, _ = prepare_and_print_ast(parse_select("select 1"), context, "hogql")
            self.assertIn("SELECT 1", sql)

    def test_deadline_is_checked_during_view_expansion(self) -> None:
        context = self._context({"leaf": "select 1 as x"})
        with patch("posthog.hogql.compilation.time.monotonic", return_value=0.0) as clock:

            def parse_slow_view(query: str) -> ast.SelectQuery | ast.SelectSetQuery:
                parsed = parse_select(query)
                clock.return_value = COMPILATION_TIMEOUT_SECONDS + 1
                return parsed

            with patch("posthog.hogql.resolver.parse_select", side_effect=parse_slow_view):
                with self.assertRaisesRegex(TransientQueryError, "compilation exceeded its time limit"):
                    resolve_types(parse_select("select * from leaf"), context, "hogql")


class TestInheritedCtes(SimpleTestCase):
    @parameterized.expand([(False,), (True,)])
    def test_only_bound_cte_references_cross_resolver_scopes(self, bound: bool) -> None:
        context = HogQLContext(database=Database(), enable_select_queries=True)
        parent = resolve_types(
            parse_select("WITH shared AS (SELECT 1 AS value) SELECT value FROM shared"), context, "clickhouse"
        )
        assert isinstance(parent.type, ast.SelectQueryType)
        query = clone_expr(parent, clear_types=True) if bound else parse_select("SELECT value FROM shared")
        assert isinstance(query, ast.SelectQuery)
        query.ctes = None
        if bound:
            resolved = resolve_types(query, context, "clickhouse", scopes=[parent.type])
            assert isinstance(resolved.type, ast.SelectQueryType)
            assert isinstance(resolved.type.columns["value"].resolve_constant_type(context), ast.IntegerType)
        else:
            with self.assertRaises(QueryError):
                resolve_types(query, context, "clickhouse", scopes=[parent.type])

    @parameterized.expand(
        [
            ("SELECT team_id, event FROM events", ["team_id", "event"]),
            ("SELECT team_id, id FROM system.batch_exports", ["team_id", "id"]),
        ]
    )
    def test_asterisk_over_cte_keeps_every_selected_column(self, cte_body: str, expected: list[str]) -> None:
        context = HogQLContext(database=Database(), enable_select_queries=True)
        query = resolve_types(parse_select(f"WITH c AS ({cte_body}) SELECT * FROM c"), context, "clickhouse")

        assert isinstance(query.type, ast.SelectQueryType)
        assert list(query.type.columns) == expected


class TestResolver(BaseTest):
    maxDiff = None
    snapshot: Any

    @parameterized.expand(
        [
            ("invalid_json", "not JSON", "Invalid insight actor query"),
            (
                "sql_source",
                json.dumps(
                    {"kind": "ActorsQuery", "source": {"kind": "HogQLQuery", "query": "SELECT id FROM persons"}}
                ),
                "product analytics datapoint",
            ),
            (
                "custom_funnel_aggregation",
                json.dumps(
                    {
                        "kind": "ActorsQuery",
                        "source": {
                            "kind": "FunnelsActorsQuery",
                            "source": {
                                "kind": "FunnelsQuery",
                                "series": [{"kind": "EventsNode", "event": "signup"}],
                                "funnelsFilter": {"funnelAggregateByHogQL": "properties.$account_id"},
                            },
                        },
                    }
                ),
                "does not identify PostHog users or groups",
            ),
            ("oversized", "x" * 100_001, "too large"),
        ]
    )
    def test_matches_insight_rejects_invalid_selection(self, _name: str, selection: str, error: str) -> None:
        expr = self._select(
            "SELECT count() FROM events WHERE matchesInsight({selection})", {"selection": ast.Constant(value=selection)}
        )
        with self.assertRaisesRegex(QueryError, error):
            resolve_types(expr, self.context, dialect="clickhouse")

    def test_matches_insight_requires_events_scope(self) -> None:
        with self.assertRaisesRegex(QueryError, "only be used with the events table"):
            resolve_types(self._select("SELECT matchesInsight('{}') FROM persons"), self.context, dialect="clickhouse")

    def test_matches_insight_rejects_nested_selection(self) -> None:
        selection = {
            "kind": "ActorsQuery",
            "source": {
                "kind": "InsightActorsQuery",
                "day": "2026-01-02",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "EventsNode", "event": "$pageview"}],
                    "properties": [{"type": "hogql", "key": "matchesInsight('{}')"}],
                    "dateRange": {"date_from": "2026-01-01", "date_to": "2026-01-03"},
                },
            },
        }
        expr = self._select(
            "SELECT count() FROM events WHERE matchesInsight({selection})",
            {"selection": ast.Constant(value=json.dumps(selection))},
        )
        with self.assertRaisesRegex(QueryError, "cannot contain another"):
            resolve_types(expr, self.context, dialect="clickhouse")

    def _select(self, query: str, placeholders: Optional[dict[str, ast.Expr]] = None) -> ast.SelectQuery:
        return cast(
            ast.SelectQuery,
            clone_expr(parse_select(query, placeholders=placeholders), clear_locations=True),
        )

    def _print_hogql(self, select: str):
        expr = self._select(select)
        return prepare_and_print_ast(
            expr,
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "hogql",
        )[0]

    # _fetch_sources hits Postgres a dozen times and its inputs never change within this class
    # (fixed team, no warehouse objects), so cache the fetched sources per effective modifiers —
    # the only input that varies (via @override_settings). Building the Database stays per-test
    # because several tests mutate their instance's tables.
    _sources_cache: ClassVar[dict[str, Any]] = {}

    def setUp(self):
        modifiers = create_default_modifiers_for_team(self.team)
        cache_key = modifiers.model_dump_json()
        sources = TestResolver._sources_cache.get(cache_key)
        if sources is None:
            sources = Database._fetch_sources(team=self.team, modifiers=modifiers)
            TestResolver._sources_cache[cache_key] = sources
        self.database = Database._build_from_sources(sources)
        self.context = HogQLContext(database=self.database, team_id=self.team.pk, enable_select_queries=True)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_events_table(self):
        expr = self._select("SELECT event, events.timestamp FROM events WHERE events.event = 'test'")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    def test_will_not_run_twice(self):
        expr = self._select("SELECT event, events.timestamp FROM events WHERE events.event = 'test'")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        with self.assertRaises(ResolutionError) as context:
            expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        self.assertEqual(
            str(context.exception),
            "Type already resolved for SelectQuery (SelectQueryType). Can't run again.",
        )

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_events_table_alias(self):
        expr = self._select("SELECT event, e.timestamp FROM events e WHERE e.event = 'test'")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_events_table_column_alias(self):
        expr = self._select("SELECT event as ee, ee, ee as e, e.timestamp FROM events e WHERE e.event = 'test'")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    def test_resolve_table_column_aliases_dialect_guard(self):
        expr = self._select("SELECT 1 FROM events AS e (event_alias)")

        # Resolver allows column_aliases in any dialect; the printer enforces the dialect guard
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert isinstance(resolved.select_from, ast.JoinExpr)
        assert resolved.select_from.column_aliases == ["event_alias"]

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(resolved.select_from, ast.JoinExpr)
        assert resolved.select_from.column_aliases == ["event_alias"]

    def test_resolve_limit_percent_dialect_guard(self):
        expr = self._select("SELECT 1 FROM events LIMIT 10 %")

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert resolved.limit_percent is True

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert resolved.limit_percent is True

    def test_resolve_limit_percent_expression_guard_clickhouse(self):
        expr = self._select("SELECT 1 FROM events LIMIT (60 + 7) %")

        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="clickhouse")
        self.assertEqual(
            str(context.exception),
            "LIMIT percent with expressions is not supported in clickhouse dialect",
        )

    def test_resolve_limit_percent_range_guard(self):
        expr = self._select("SELECT 1 FROM events LIMIT (100.1) %")

        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="postgres")
        self.assertEqual(
            str(context.exception),
            "Limit percent must be between 0 and 100",
        )

    @parameterized.expand(
        [
            ("current_date",),
            ("current_time",),
            ("current_timestamp",),
            ("localtime",),
            ("localtimestamp",),
        ]
    )
    def test_postgres_current_date_keyword_resolves_to_keyword(self, keyword: str):
        expr = self._select(f"SELECT {keyword}")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))

        assert len(resolved.select) == 1
        select_expr = resolved.select[0]
        assert isinstance(select_expr, ast.Keyword)
        assert select_expr.name == keyword

    def test_postgres_current_date_alias_not_treated_as_keyword(self):
        expr = self._select(
            """
            SELECT
                distinct_id as current_date
            FROM
                events
            WHERE
                current_date is not null
            """
        )
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))

        assert isinstance(resolved.where, ast.CompareOperation)
        left = resolved.where.left
        if isinstance(left, ast.Alias):
            left = left.expr
        assert isinstance(left, ast.Field)

    @parameterized.expand(
        [
            ("events.created_at", None),
            ("created_at", None),
            ("e.created_at", "e"),
            ("events.created_at", "e"),
        ]
    )
    def test_resolve_exclude_qualified_columns(self, exclude, alias):
        expr = ast.SelectQuery(
            select=[ast.ColumnsExpr(all_columns=True, exclude=[exclude])],
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"]), alias=alias),
        )

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        selected_names = [str(field.chain[-1]) for field in resolved.select if isinstance(field, ast.Field)]
        assert "created_at" not in selected_names

    def test_resolve_exclude_missing_column(self):
        expr = ast.SelectQuery(
            select=[ast.ColumnsExpr(all_columns=True, exclude=["first_names"])],
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
        )

        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="clickhouse")
        self.assertEqual(
            str(context.exception),
            'Column "first_names" in EXCLUDE list was not found in events',
        )

    def test_resolve_exclude_with_column_aliases(self):
        expr = ast.SelectQuery(
            select=[ast.ColumnsExpr(all_columns=True, exclude=["a", "b", "c"])],
            select_from=ast.JoinExpr(
                table=ast.Field(chain=["events"]),
                alias="c",
                column_aliases=["a", "b", "c"],
            ),
        )

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        selected_names = [str(field.chain[-1]) for field in resolved.select if isinstance(field, ast.Field)]
        assert "a" not in selected_names
        assert "b" not in selected_names
        assert "c" not in selected_names

    def test_column_aliases_create_column_aliased_table_type(self):
        expr = self._select("SELECT e.a FROM events AS e (a, b, c)")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert resolved.select_from is not None
        assert isinstance(resolved.select_from.type, ast.ColumnAliasedTableType)
        assert resolved.select_from.type.alias == "e"
        assert resolved.select_from.type.alias_to_original["a"] == "uuid"
        assert resolved.select_from.type.alias_to_original["b"] == "event"
        assert resolved.select_from.type.alias_to_original["c"] == "properties"

    def test_column_aliases_remaining_columns_keep_original_names(self):
        expr = self._select("SELECT e.timestamp FROM events AS e (a, b, c)")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert resolved.select_from is not None
        assert isinstance(resolved.select_from.type, ast.ColumnAliasedTableType)
        # timestamp was not aliased, so it maps to itself
        assert resolved.select_from.type.alias_to_original["timestamp"] == "timestamp"

    def test_column_aliases_original_name_not_resolvable(self):
        expr = self._select("SELECT e.uuid FROM events AS e (a, b, c)")
        with self.assertRaises(QueryError) as ctx:
            resolve_types(expr, self.context, dialect="clickhouse")
        assert "Field not found: uuid" in str(ctx.exception)

    def test_column_aliases_star_expands_to_aliased_names(self):
        expr = self._select("SELECT * FROM (SELECT 1 AS x, 2 AS y, 3 AS z) AS s (a, b, c)")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        selected_names = []
        for item in resolved.select:
            if isinstance(item, ast.Field):
                selected_names.append(str(item.chain[-1]))
            elif isinstance(item, ast.Alias):
                selected_names.append(item.alias)
        assert "a" in selected_names
        assert "b" in selected_names
        assert "c" in selected_names

    def test_column_aliases_unqualified_field_resolves(self):
        expr = self._select("SELECT a FROM events AS e (a, b, c)")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert len(resolved.select) > 0
        node = resolved.select[0]
        # Fields get wrapped in a hidden Alias during resolution
        assert isinstance(node, ast.Alias)
        assert isinstance(node.type, ast.FieldAliasType)
        assert node.type.alias == "a"
        field_type = node.type.type
        assert isinstance(field_type, ast.FieldType)
        assert field_type.name == "a"
        assert isinstance(field_type.table_type, ast.ColumnAliasedTableType)

    def test_column_aliases_too_many_aliases_error(self):
        expr = ast.SelectQuery(
            select=[ast.Field(chain=["a"])],
            select_from=ast.JoinExpr(
                table=ast.Field(chain=["events"]),
                alias="e",
                column_aliases=["c" + str(i) for i in range(100)],
            ),
        )
        with self.assertRaises(QueryError) as ctx:
            resolve_types(expr, self.context, dialect="clickhouse")
        assert "alias(es) were provided" in str(ctx.exception)

    def test_column_aliases_duplicate_alias_error(self):
        expr = self._select("SELECT e.a FROM events AS e (a, a, c)")
        with self.assertRaises(QueryError) as ctx:
            resolve_types(expr, self.context, dialect="clickhouse")
        assert "Duplicate column alias 'a'" in str(ctx.exception)

    def test_resolve_replace_columns(self):
        expr = self._select("SELECT (* REPLACE (1 AS event)) FROM events")

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        selected_names = [str(field.chain[-1]) for field in resolved.select if isinstance(field, ast.Field)]
        assert "event" not in selected_names

        aliases = [alias for alias in resolved.select if isinstance(alias, ast.Alias)]
        assert any(
            alias.alias == "event" and isinstance(alias.expr, ast.Constant) and alias.expr.value == 1
            for alias in aliases
        )

    def test_resolve_replace_columns_with_exclude(self):
        expr = self._select("SELECT (* EXCLUDE (uuid) REPLACE (1 AS event)) FROM events")

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        selected_names = [str(field.chain[-1]) for field in resolved.select if isinstance(field, ast.Field)]
        assert "uuid" not in selected_names
        assert "event" not in selected_names

        aliases = [alias for alias in resolved.select if isinstance(alias, ast.Alias)]
        assert any(
            alias.alias == "event" and isinstance(alias.expr, ast.Constant) and alias.expr.value == 1
            for alias in aliases
        )

    def test_resolve_replace_missing_column(self):
        expr = self._select("SELECT (* REPLACE (1 AS does_not_exist)) FROM events")

        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="postgres")
        self.assertEqual(
            str(context.exception),
            'Column "does_not_exist" in REPLACE list was not found in events',
        )

    def test_resolve_replace_exclude_same_column(self):
        expr = self._select("SELECT (* EXCLUDE (event) REPLACE (1 AS event)) FROM events")

        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="postgres")
        self.assertEqual(
            str(context.exception),
            'Column "event" cannot occur in both EXCLUDE and REPLACE list',
        )

    def test_resolve_replace_expression_references_excluded_column(self):
        expr = self._select("SELECT (* EXCLUDE (event) REPLACE (concat(event, 'x') AS other)) FROM events")

        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="postgres")
        self.assertEqual(
            str(context.exception),
            'Replace expression for "other" cannot reference excluded column "event"',
        )

    def test_resolve_replace_with_column_aliases_success(self):
        expr = self._select(
            "SELECT (* REPLACE (0 AS a)) FROM (SELECT 1 AS customer_id, 2 AS b, 3 AS c) AS customers (a, b, c)"
        )

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        selected_names = [str(field.chain[-1]) for field in resolved.select if isinstance(field, ast.Field)]
        assert "a" not in selected_names
        aliases = [alias for alias in resolved.select if isinstance(alias, ast.Alias)]
        assert any(
            alias.alias == "a" and isinstance(alias.expr, ast.Constant) and alias.expr.value == 0 for alias in aliases
        )

    def test_resolve_replace_with_column_aliases_missing_column(self):
        expr = self._select(
            "SELECT (* REPLACE (0 AS customer_id)) FROM (SELECT 1 AS customer_id, 2 AS b, 3 AS c) AS customers (a, b, c)"
        )

        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="postgres")
        self.assertEqual(
            str(context.exception),
            'Column "customer_id" in REPLACE list was not found in customers',
        )

    def test_resolve_unpivot_tuple_shape_guard(self):
        expr = self._select(
            "SELECT field_name, field_value FROM events UNPIVOT ((field_value) FOR field_name IN ((event, uuid)))"
        )

        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="postgres")
        self.assertEqual(
            str(context.exception),
            "UNPIVOT value and name columns must both be tuples or both be single columns",
        )

    def test_resolve_unpivot_tuple_length_guard(self):
        expr = self._select(
            "SELECT field_name, field_value FROM events UNPIVOT ((field_value, other_value) FOR (field_name, other_name) IN ((event)))"
        )

        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="postgres")
        self.assertEqual(
            str(context.exception),
            "UNPIVOT IN values must be tuples of length 2",
        )

    def test_resolve_lambda_style_dialect_guard(self):
        expr = self._select("SELECT lambda x: x + 1")

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert isinstance(resolved.select[0], ast.Lambda)

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(resolved.select[0], ast.Lambda)

    def test_resolve_array_slice_dialect_guard(self):
        expr = self._select("SELECT [1, 2, 3][1:2]")

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert isinstance(resolved.select[0], ast.ArraySlice)

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(resolved.select[0], ast.ArraySlice)

    def test_resolve_try_cast_dialect_guard(self):
        expr = self._select("SELECT try_cast(1 AS Int64)")

        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="clickhouse")
        self.assertEqual(str(context.exception), "TRY_CAST is not allowed in clickhouse dialect")

        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(resolved.select[0], ast.TryCast)

    def test_resolve_is_distinct_from_unresolved_field(self):
        expr = self._select("SELECT missing is distinct from 1")
        with self.assertRaises(QueryError) as context:
            resolve_types(expr, self.context, dialect="clickhouse")
        self.assertEqual(str(context.exception), "Unable to resolve field: missing")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_events_table_column_alias_inside_subquery(self):
        expr = self._select("SELECT b FROM (select event as b, timestamp as c from events) e WHERE e.b = 'test'")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    def test_resolve_subquery_no_field_access(self):
        # From ClickHouse's GitHub: "Aliases defined outside of subquery are not visible in subqueries (but see below)."
        expr = self._select(
            "SELECT event, (select count() from events where event = e.event) as c FROM events e where event = '$pageview'"
        )
        with self.assertRaises(QueryError) as e:
            expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        message = str(e.exception)
        self.assertTrue(message.startswith("Unable to resolve field: e. Available fields: "), message)
        self.assertNotIn("custom property", message)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_constant_type(self):
        with time_machine.travel("2020-01-10 00:00:00", tick=False):
            expr = self._select(
                "SELECT 1, 'boo', true, 1.1232, null, {date}, {datetime}, {uuid}, {array}, {array12}, {tuple}",
                placeholders={
                    "date": ast.Constant(value=date(2020, 1, 10)),
                    "datetime": ast.Constant(value=datetime(2020, 1, 10, 0, 0, 0, tzinfo=UTC)),
                    "uuid": ast.Constant(value=UUID("00000000-0000-4000-8000-000000000000")),
                    "array": ast.Constant(value=[]),
                    "array12": ast.Constant(value=[1, 2]),
                    "tuple": ast.Constant(value=(1, 2, 3)),
                },
            )
            expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
            assert pretty_dataclasses(expr) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_boolean_operation_types(self):
        expr = self._select("SELECT 1 and 1, 1 or 1, not true")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    def test_resolve_errors(self):
        queries = [
            "SELECT event, (select count() from events where event = x.event) as c FROM events x where event = '$pageview'",
            "SELECT x, (SELECT 1 AS x)",
            "SELECT x IN (SELECT 1 AS x)",
            "SELECT events.x FROM (SELECT event as x FROM events) AS t",
            "SELECT x.y FROM (SELECT event as y FROM events AS x) AS t",
        ]
        for query in queries:
            with self.assertRaises(QueryError) as e:
                resolve_types(self._select(query), self.context, dialect="clickhouse")
            self.assertIn("Unable to resolve field:", str(e.exception))

    def test_unresolved_field_type(self):
        query = "SELECT x"
        # raises with ClickHouse
        with self.assertRaises(QueryError):
            resolve_types(self._select(query), self.context, dialect="clickhouse")
        # does not raise with HogQL
        select = self._select(query)
        select = cast(ast.SelectQuery, resolve_types(select, self.context, dialect="hogql"))
        assert isinstance(select.select[0].type, ast.UnresolvedFieldType)

    def test_unknown_table_suggests_close_matches(self):
        with self.assertRaises(QueryError) as ctx:
            resolve_types(
                self._select("SELECT 1 FROM event"),  # typo: 'event' singular
                self.context,
                dialect="clickhouse",
            )
        message = str(ctx.exception)
        self.assertIn("Unknown table `event`", message)
        self.assertIn("Did you mean:", message)
        self.assertIn("events", message)

    @parameterized.expand(
        [
            # user_id isn't on events, but distinct_id and person_id are close enough to suggest
            (
                "close_field_name",
                "SELECT user_id FROM events",
                "Unable to resolve field: user_id. Did you mean: ",
                "()",
            ),
            ("zero_argument_function", "SELECT today FROM events", "Did you mean: today()?", None),
            ("function_with_optional_argument", "SELECT now FROM events", "Did you mean: now()", None),
            ("function_that_requires_arguments", "SELECT toDate FROM events", "Available fields: ", "toDate()"),
        ]
    )
    def test_unresolved_field_suggests_close_matches(
        self, _name: str, query: str, expected: str, not_expected: str | None
    ) -> None:
        with self.assertRaises(QueryError) as ctx:
            resolve_types(self._select(query), self.context, dialect="clickhouse")
        message = str(ctx.exception)
        self.assertIn(expected, message)
        if not_expected is not None:
            self.assertNotIn(not_expected, message)

    @parameterized.expand(
        [
            (
                "table_columns",
                "SELECT group_type_index FROM groups",
                {"index", "key", "properties"},
                {"team_id", "revenue_analytics"},
                " If group_type_index is a custom property, read it as properties.group_type_index.",
            ),
            (
                "quoted_property_name",
                "SELECT `checkout plan` FROM events",
                {"event", "timestamp", "properties"},
                {"team_id", "pdi", "poe", "goe_0", "override"},
                " If checkout plan is a custom property, read it as properties.`checkout plan`.",
            ),
            ("aliased_subquery", "SELECT x FROM (SELECT 1 AS a, 2 AS b) AS t", {"a", "b"}, set(), None),
            ("non_json_properties", "SELECT zz FROM (SELECT 1 AS properties) AS t", {"properties"}, set(), None),
            (
                "ambiguous_properties",
                "SELECT zz FROM events e JOIN persons p ON e.person_id = p.id",
                {"properties", "event"},
                set(),
                " If a field name exists in multiple tables, qualify it with the table name or alias.",
            ),
            (
                "column_aliased_table",
                "SELECT zz FROM events AS e(a, b)",
                {"a", "b", "properties"},
                {"uuid", "event"},
                " If zz is a custom property, read it as properties.zz.",
            ),
        ]
    )
    def test_unresolved_field_without_close_match_lists_available_fields(
        self, _name: str, query: str, listed: set[str], not_listed: set[str], expected_hint: str | None
    ) -> None:
        with self.assertRaises(QueryError) as ctx:
            resolve_types(self._select(query), self.context, dialect="clickhouse")

        message = str(ctx.exception)
        fields_part, _, hint = message.partition("Available fields: ")[2].partition(".")
        fields = set(fields_part.split(", "))
        self.assertLessEqual(listed, fields, message)
        self.assertFalse(not_listed & fields, message)
        self.assertEqual(hint, expected_hint or "", message)

    @parameterized.expand(
        [
            (
                "aliases_first",
                "SELECT beta AS picked, zz FROM (SELECT 1 AS gamma, 2 AS beta, 3 AS alpha) AS t",
                "picked, gamma, beta, alpha.",
            ),
            (
                "joined_tables",
                "SELECT zz FROM (SELECT 1 AS shared, 2 AS left_only) AS l "
                "JOIN (SELECT 1 AS shared, 2 AS right_only) AS r ON l.shared = r.shared",
                "shared, left_only, right_only."
                " If a field name exists in multiple tables, qualify it with the table name or alias.",
            ),
        ]
    )
    def test_unresolved_field_lists_columns_in_order(self, _name: str, query: str, expected: str) -> None:
        with self.assertRaises(QueryError) as ctx:
            resolve_types(self._select(query), self.context, dialect="clickhouse")

        self.assertEqual(str(ctx.exception), f"Unable to resolve field: zz. Available fields: {expected}")

    @parameterized.expand([(30, ""), (31, ", and 1 more")])
    def test_unresolved_field_caps_available_columns(self, column_count: int, expected_more: str) -> None:
        columns = [f"column_{index:02}" for index in range(column_count, 0, -1)]
        select = ", ".join(f"1 AS {column}" for column in columns)
        with self.assertRaises(QueryError) as ctx:
            resolve_types(self._select(f"SELECT zz FROM (SELECT {select}) AS t"), self.context, dialect="clickhouse")

        expected_fields = ", ".join(columns[:30])
        self.assertEqual(
            str(ctx.exception), f"Unable to resolve field: zz. Available fields: {expected_fields}{expected_more}."
        )

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_lazy_pdi_person_table(self):
        expr = self._select("select distinct_id, person.id from person_distinct_ids")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_lazy_events_pdi_table(self):
        expr = self._select("select event, pdi.person_id from events")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_lazy_events_pdi_table_aliased(self):
        expr = self._select("select event, e.pdi.person_id from events e")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_lazy_events_pdi_person_table(self):
        expr = self._select("select event, pdi.person.id from events")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_lazy_events_pdi_person_table_aliased(self):
        expr = self._select("select event, e.pdi.person.id from events e")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_virtual_events_poe(self):
        expr = self._select("select event, poe.id from events")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(expr) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_union_all(self):
        node = self._select("select event, timestamp from events union all select event, timestamp from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_call_type(self):
        node = self._select("select max(timestamp) from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    def test_resolve_cte_types(self):
        node = self._select("with cte as (select event from events) select event from cte")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert isinstance(node.select[0], ast.Alias)

        printed = self._print_hogql("with cte as (select event from events) select event from cte")

        assert printed == "WITH cte AS (SELECT event FROM events) SELECT event FROM cte LIMIT 50000"

    @parameterized.expand(
        [
            ("SELECT event FROM (SELECT event FROM events) AS e", ["events"]),
            ("WITH event_cte AS (SELECT event FROM events) SELECT event FROM event_cte", ["events"]),
        ]
    )
    def test_extract_base_table_types(self, query: str, expected_tables: list[str]):
        node = self._select(query)
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        assert node.type is not None
        table_names = [table_type.table.to_printed_hogql() for table_type in extract_base_table_types(node.type)]

        self.assertEqual(table_names, expected_tables)

    def test_extract_base_table_types_from_select_set_type(self):
        select_set_type = ast.SelectSetQueryType(
            types=[
                ast.SelectQueryType(tables={"events": ast.TableType(table=EventsTable())}),
                ast.SelectQueryType(tables={"persons": ast.TableType(table=PersonsTable())}),
            ]
        )

        table_names = [table_type.table.to_printed_hogql() for table_type in extract_base_table_types(select_set_type)]

        self.assertEqual(table_names, ["events", "persons"])

    @parameterized.expand(
        [
            (
                "table_names",
                {
                    "events": ast.TableType(table=EventsTable()),
                    "persons": ast.TableType(table=PersonsTable()),
                },
                "events.properties, persons.properties",
            ),
            (
                "table_aliases",
                {
                    "e": ast.TableAliasType(alias="e", table_type=ast.TableType(table=EventsTable())),
                    "p": ast.TableAliasType(alias="p", table_type=ast.TableType(table=PersonsTable())),
                },
                "e.properties, p.properties",
            ),
        ]
    )
    def test_lookup_field_by_name_lists_ambiguous_field_sources(
        self, _label: str, tables: dict[str, ast.TableOrSelectType], expected_sources: str
    ):
        scope = ast.SelectQueryType(tables=tables)

        with self.assertRaises(QueryError) as context:
            lookup_field_by_name(scope, "properties", self.context)

        self.assertEqual(
            str(context.exception),
            f"Ambiguous query. Found multiple sources for field: properties ({expected_sources}). "
            "Use a qualified field name.",
        )

    def test_select_set_order_by_prints(self):
        printed = self._print_hogql("select 1 union all select 2 order by 1")
        self.assertEqual(printed, "SELECT 1 LIMIT 50000 UNION ALL SELECT 2 ORDER BY 1 ASC LIMIT 50000")

    def test_ctes_loop(self):
        with self.assertRaises(QueryError) as e:
            self._print_hogql("with cte as (select * from cte) select * from cte")
        self.assertIn("Unknown table `cte`.", str(e.exception))

    def test_ctes_basic_column(self):
        expr = self._print_hogql("with 1 as cte select cte from events")
        self.assertEqual(expr, "WITH 1 AS cte SELECT cte FROM events LIMIT 50000")

    def test_ctes_recursive_column(self):
        self.assertEqual(
            self._print_hogql("with 1 as cte, cte as soap select soap from events"),
            "WITH 1 AS cte, cte AS soap SELECT soap FROM events LIMIT 50000",
        )

    def test_ctes_field_access(self):
        self.assertEqual(
            self._print_hogql("with properties as cte select cte.$browser from events"),
            "WITH properties AS cte SELECT cte.$browser FROM events LIMIT 50000",
        )

    def test_ctes_column_alias_referencing_table_field(self):
        self.assertEqual(
            self._print_hogql("with timestamp as ts select ts from events"),
            "WITH timestamp AS ts SELECT ts FROM events LIMIT 50000",
        )
        self.assertEqual(
            self._print_hogql("with toStartOfDay(timestamp) as day select day, count() from events group by day"),
            "WITH toStartOfDay(timestamp) AS day SELECT day, count() FROM events GROUP BY day LIMIT 50000",
        )

    @parameterized.expand([("clickhouse",), ("hogql",), ("postgres",)])
    def test_nested_scalar_subquery_reports_terminal_error_without_exhausting_budget(self, dialect: HogQLDialect):
        query = "SELECT missing"
        for index in range(18):
            query = f"WITH ({query}) AS x{index} SELECT x{index}"
        with patch("posthog.hogql.compilation.time.monotonic", side_effect=count(0, 0.01)):
            if dialect == "clickhouse":
                with self.assertRaisesRegex(QueryError, "Unable to resolve field: missing"):
                    resolve_types(self._select(query), self.context, dialect=dialect)
            else:
                resolve_types(self._select(query), self.context, dialect=dialect)
                self.assertEqual([error.message for error in self.context.errors], ["Unable to resolve field: missing"])

    def test_scalar_subquery_can_wait_for_an_outer_scalar_alias(self):
        self.assertEqual(
            self._print_hogql("WITH timestamp AS t, (SELECT t) AS u SELECT u FROM events"),
            "WITH timestamp AS t, (SELECT t) AS u SELECT u FROM events LIMIT 50000",
        )

    def test_inherited_constant_alias_remains_available_to_earlier_joins(self):
        resolved = resolve_types(
            self._select(
                "WITH 1 AS value SELECT (WITH value AS y SELECT y FROM numbers(1) AS n "
                "JOIN numbers(1) AS m ON n.number = y JOIN numbers(1) AS p ON n.number = p.number)"
            ),
            self.context,
            dialect="clickhouse",
        )
        self.assertIsInstance(resolved.type, ast.SelectQueryType)
        self.assertEqual(self.context.errors, [])

    @parameterized.expand(
        [
            ("pivot", "numbers(1) PIVOT (count() FOR number IN (0))"),
            ("unpivot", "numbers(1) UNPIVOT (value FOR name IN (number))"),
        ]
    )
    def test_temporary_join_scope_does_not_complete_enclosing_from(self, _name: str, source: str):
        resolved = resolve_types(
            self._select(
                "WITH '' AS properties SELECT (WITH properties AS y SELECT groupArray(y) "
                f"FROM {source} JOIN raw_persons AS t ON 1 = length(y) * 0)"
            ),
            self.context,
            dialect="hogql",
        )
        inner = resolved.select[0]
        assert isinstance(inner, ast.SelectQuery) and inner.ctes is not None
        field_type = inner.ctes["y"].expr.type
        while isinstance(field_type, ast.FieldAliasType):
            field_type = field_type.type
        assert isinstance(field_type, ast.FieldType)
        self.assertEqual(field_type.name, "properties")
        assert isinstance(field_type.table_type, ast.TableAliasType)
        self.assertEqual(field_type.table_type.alias, "t")
        self.assertEqual(self.context.errors, [])

    def test_nested_scalar_subqueries_wait_for_their_from_without_repeated_resolution(self):
        query = "SELECT 1"
        for index in range(18):
            query = f"WITH (({query}), e{index}.timestamp) AS a{index} SELECT a{index} FROM events e{index}"
        with patch("posthog.hogql.compilation.time.monotonic", side_effect=count(0, 0.01)):
            resolved = resolve_types(self._select(query), self.context, dialect="clickhouse")
        self.assertIsInstance(resolved.type, ast.SelectQueryType)
        self.assertEqual(self.context.errors, [])

    def test_scalar_keyword_alias_is_available_to_a_table_cte_before_from(self):
        resolved = resolve_types(
            self._select("WITH 1 AS seed, current_date AS d, t AS (SELECT d) SELECT * FROM t"),
            self.context,
            dialect="postgres",
        )
        assert resolved.ctes is not None
        self.assertIsInstance(resolved.ctes["d"].expr, ast.Keyword)
        self.assertEqual(self.context.errors, [])

    @parameterized.expand(
        [
            ("table_cte", "WITH 5 AS n SELECT * FROM (WITH n * 2 AS m, t AS (SELECT m AS v) SELECT v FROM t)"),
            ("from_subquery", "WITH 5 AS n SELECT * FROM (WITH n * 2 AS m SELECT v FROM (SELECT m AS v))"),
        ]
    )
    def test_alias_built_from_an_outer_alias_is_available_before_from(self, _name: str, query: str):
        resolved = resolve_types(self._select(query), self.context, dialect="clickhouse")
        self.assertIsInstance(resolved.type, ast.SelectQueryType)
        self.assertEqual(self.context.errors, [])

    def test_pre_from_alias_cannot_capture_outer_table_bound_alias(self):
        with self.assertRaisesRegex(QueryError, "references another SELECT's tables"):
            resolve_types(
                self._select(
                    "WITH t.properties AS x "
                    "SELECT (WITH (SELECT x) AS y SELECT y FROM raw_persons AS t LIMIT 1) "
                    "FROM (SELECT '' AS properties) AS t LIMIT 1"
                ),
                self.context,
                dialect="clickhouse",
            )

    def test_pending_alias_classification_uses_owner_namespace(self):
        with self.assertRaisesRegex(QueryError, "references another SELECT's tables"):
            resolve_types(
                self._select(
                    "WITH t.properties AS x, x AS y "
                    "SELECT (SELECT groupArray(y) FROM raw_persons AS t) "
                    "FROM (SELECT '' AS properties) AS t "
                    "JOIN (WITH '' AS x SELECT y) AS u ON 1 = 1"
                ),
                self.context,
                dialect="clickhouse",
            )

    def test_forward_local_alias_shadows_outer_constant_before_from(self):
        with self.assertRaisesRegex(QueryError, "references another SELECT's tables"):
            resolve_types(
                self._select(
                    "WITH '' AS x SELECT (WITH (SELECT x) AS y, t.properties AS x "
                    "SELECT (SELECT y FROM raw_persons AS t LIMIT 1) "
                    "FROM (SELECT '' AS properties) AS t)"
                ),
                self.context,
                dialect="clickhouse",
            )

    def test_sibling_inline_alias_does_not_make_a_local_constant_table_bound(self):
        resolved = resolve_types(
            self._select(
                "SELECT (WITH plus(number AS z, 1) AS v SELECT v FROM numbers(1)), "
                "(WITH 1 AS z, z AS k SELECT (SELECT k FROM numbers(1)))"
            ),
            self.context,
            dialect="clickhouse",
        )
        self.assertIsInstance(resolved.type, ast.SelectQueryType)
        self.assertEqual(self.context.errors, [])

    def test_scalar_alias_with_its_own_from_does_not_bind_an_outer_table_field(self):
        with self.assertRaisesRegex(QueryError, "Unable to resolve field: n"):
            resolve_types(
                self._select("SELECT (WITH number AS n, t AS (SELECT n) SELECT * FROM t) FROM numbers(1)"),
                self.context,
                dialect="clickhouse",
            )

    def test_ctes_column_alias_referencing_joined_table(self):
        self.assertEqual(
            self._print_hogql(
                "with toStartOfDay(timestamp) as day select event from events join persons on toStartOfDay(persons.created_at) = day"
            ),
            "WITH toStartOfDay(timestamp) AS day SELECT event FROM events JOIN persons ON equals(toStartOfDay(persons.created_at), day) LIMIT 50000",
        )

    def test_ctes_column_alias_in_join_on_referencing_joined_table(self):
        self.assertEqual(
            self._print_hogql(
                "with toStartOfDay(persons.created_at) as pday select event from events join persons on toStartOfDay(timestamp) = pday"
            ),
            "WITH toStartOfDay(persons.created_at) AS pday SELECT event FROM events JOIN persons ON equals(toStartOfDay(timestamp), pday) LIMIT 50000",
        )

    def test_ctes_column_alias_not_in_scope_raises(self):
        with self.assertRaises(QueryError) as e:
            resolve_types(
                self._select("with no_such_column as alias select alias from events"),
                self.context,
                dialect="clickhouse",
            )
        self.assertIn("Unable to resolve field: no_such_column", str(e.exception))

    def test_ctes_column_alias_forward_join_reference_raises(self):
        with self.assertRaises(QueryError) as e:
            resolve_types(
                self._select(
                    "with persons.created_at as pdate select e.event from events e join numbers(1) n on n.number = 0 and toDate(pdate) = today() join persons on e.distinct_id = persons.id"
                ),
                self.context,
                dialect="clickhouse",
            )
        self.assertIn("Unable to resolve field: pdate", str(e.exception))

    def test_long_pending_alias_chain_in_join(self):
        aliases = ["n.number AS a0", *(f"a{i - 1} AS a{i}" for i in range(1, 1100))]
        query = f"WITH {', '.join(aliases)} SELECT a1099 FROM numbers(1) n JOIN numbers(1) m ON a1099 = m.number"
        resolved = resolve_types(self._select(query), self.context, dialect="clickhouse")
        self.assertIsInstance(resolved.type, ast.SelectQueryType)

    def test_alias_chain_column_precedence_ignores_later_joins(self):
        query = (
            "WITH e0.event AS event, event AS ev SELECT ev FROM events e0 "
            "JOIN groups g0 ON ev = g0.key JOIN events e1 ON 1 = 1"
        )
        resolved = resolve_types(self._select(query), self.context, dialect="clickhouse")
        self.assertIsInstance(resolved.type, ast.SelectQueryType)

    def test_cached_alias_cannot_read_later_join_from_earlier_constraint(self):
        with self.assertRaisesRegex(QueryError, "later JOIN"):
            resolve_types(
                self._select(
                    "WITH n2.number AS x, x + 1 AS y SELECT y FROM numbers(1) n0 "
                    "JOIN numbers(1) n1 ON y = 1 JOIN numbers(1) n2 ON y = 1"
                ),
                self.context,
                dialect="clickhouse",
            )

    def test_invalid_scalar_alias_in_join_constraint_reports_the_missing_name(self):
        with self.assertRaises(QueryError) as e:
            resolve_types(
                self._select(
                    """
                    with non_existent_table.col as bad_alias
                    select 1
                    from events e
                    join numbers(1) n1 on 1=1 and bad_alias = 1
                    join numbers(1) n2 on 1=1 and bad_alias = 1
                    """
                ),
                self.context,
                dialect="clickhouse",
            )
        self.assertIn("Unable to resolve field: non_existent_table", str(e.exception))
        self.assertNotIn("later JOIN", str(e.exception))

    def test_ctes_scalar_alias_resolved_in_later_joins(self):
        self.assertEqual(
            self._print_hogql(
                """
                with n2.number as v
                select v from numbers(1) n0
                join numbers(1) n1 on 1=1
                join numbers(1) n2 on v=n0.number
                """
            ),
            "WITH n2.number AS v SELECT v FROM numbers(1) AS n0 JOIN numbers(1) AS n1 ON equals(1, 1) JOIN numbers(1) AS n2 ON equals(v, n0.number) LIMIT 50000",
        )

    def test_nested_scalar_alias_waits_for_its_late_join_dependency(self):
        resolved = resolve_types(
            self._select(
                "WITH n4.number AS x, (SELECT x) AS y SELECT y FROM numbers(1) n0 "
                "JOIN numbers(1) n1 ON 1=1 JOIN numbers(1) n2 ON 1=1 "
                "JOIN numbers(1) n3 ON 1=1 JOIN numbers(1) n4 ON y=n0.number"
            ),
            self.context,
            dialect="clickhouse",
        )
        self.assertIsInstance(resolved.type, ast.SelectQueryType)
        self.assertEqual(self.context.errors, [])

    def test_ctes_failed_speculative_resolution_does_not_leak_scopes(self):
        with self.assertRaises(QueryError) as e:
            resolve_types(
                self._select(
                    """
                    with arrayMap(x -> x + n.number, [1]) as a
                    select x from numbers(1) n
                    join numbers(1) m on a[1]=m.number
                    """
                ),
                self.context,
                dialect="clickhouse",
            )
        self.assertIn("Unable to resolve field: x", str(e.exception))

    def test_pending_outer_alias_dotted_reference_in_subquery(self):
        resolved = resolve_types(
            self._select(
                "WITH properties AS p, (SELECT p.$browser) AS b SELECT b FROM events JOIN numbers(1) n ON b = 'Chrome'"
            ),
            self.context,
            dialect="clickhouse",
        )
        self.assertIsInstance(resolved.type, ast.SelectQueryType)
        self.assertEqual(self.context.errors, [])

    @parameterized.expand(
        [
            ("lambda_argument", "arrayMap(x -> x, [1])"),
            ("outer_lambda_argument", "arrayMap(x -> arrayMap(y -> x, [1]), [1])"),
            ("select_alias", "1 AS x, x + 1"),
        ]
    )
    def test_lambda_argument_shadows_outer_table_bound_alias(self, _name: str, selected: str):
        resolved = resolve_types(
            self._select(f"WITH timestamp AS x SELECT (SELECT {selected} FROM numbers(1)) FROM events"),
            self.context,
            dialect="clickhouse",
        )
        self.assertIsInstance(resolved.type, ast.SelectQueryType)
        self.assertEqual(self.context.errors, [])

    def test_ctes_scalar_alias_dotted_property_paths_in_joins(self):
        self.assertEqual(
            self._print_hogql(
                """
                with properties.$browser as b
                select b from events e
                join numbers(1) n on b = 'Chrome'
                """
            ),
            "WITH properties.$browser AS b SELECT b FROM events AS e JOIN numbers(1) AS n ON equals(b, 'Chrome') LIMIT 50000",
        )
        self.assertEqual(
            self._print_hogql(
                """
                with properties as p, p.$browser as b
                select b from events e
                join numbers(1) n on b = 'Chrome'
                """
            ),
            "WITH properties AS p, p.$browser AS b SELECT b FROM events AS e JOIN numbers(1) AS n ON equals(b, 'Chrome') LIMIT 50000",
        )
        self.assertEqual(
            self._print_hogql(
                """
                with e.properties.$browser as b
                select b from events e
                join numbers(1) n on b = 'Chrome'
                """
            ),
            "WITH e.properties.$browser AS b SELECT b FROM events AS e JOIN numbers(1) AS n ON equals(b, 'Chrome') LIMIT 50000",
        )

    def test_ctes_subqueries(self):
        self.assertEqual(
            self._print_hogql("with my_table as (select event from events) select event from my_table"),
            "WITH my_table AS (SELECT event FROM events) SELECT event FROM my_table LIMIT 50000",
        )

        self.assertEqual(
            self._print_hogql(
                "with my_table as (select timestamp from events) select my_table.timestamp from my_table"
            ),
            "WITH my_table AS (SELECT timestamp FROM events) SELECT my_table.timestamp FROM my_table LIMIT 50000",
        )

        self.assertEqual(
            self._print_hogql("with my_table as (select timestamp from events) select timestamp from my_table"),
            "WITH my_table AS (SELECT timestamp FROM events) SELECT timestamp FROM my_table LIMIT 50000",
        )

    def test_ctes_subquery_deep(self):
        self.assertEqual(
            self._print_hogql(
                "with my_table as (select event from events), "
                "other_table as (select event from (select event from (select event from my_table))) "
                "select event from other_table"
            ),
            "WITH my_table AS (SELECT event FROM events), other_table AS (SELECT event FROM (SELECT event FROM (SELECT event FROM my_table))) SELECT event FROM other_table LIMIT 50000",
        )

    def test_ctes_subquery_recursion(self):
        self.assertEqual(
            self._print_hogql(
                "with users as (select event, timestamp as tt from events ), final as ( select tt from users ) select * from final"
            ),
            "WITH users AS (SELECT event, timestamp AS tt FROM events), final AS (SELECT tt FROM users) SELECT tt FROM final LIMIT 50000",
        )

    def test_ctes_with_aliases(self):
        self.assertEqual(
            self._print_hogql(
                "WITH initial_alias AS (SELECT 1 AS a) SELECT a FROM initial_alias AS new_alias WHERE new_alias.a=1"
            ),
            "WITH initial_alias AS (SELECT 1 AS a) SELECT a FROM initial_alias AS new_alias WHERE equals(new_alias.a, 1) LIMIT 50000",
        )

    def _cte_build_ids(self, query: str) -> list[int]:
        # A repeated id means a CTE table was rebuilt instead of served from the cache.
        built_ids: list[int] = []
        real = resolver_utils._build_cte_database_table

        def counting(select_query_type, context):
            built_ids.append(id(select_query_type))
            return real(select_query_type, context)

        with patch.object(resolver_utils, "_build_cte_database_table", side_effect=counting):
            self._print_hogql(query)
        return built_ids

    def test_cte_synthetic_table_built_at_most_once(self):
        built_ids = self._cte_build_ids(
            "with base as (select event from events), "
            "mid as (select x.event from base x, base y), "
            "top as (select p.event from mid p, mid q) "
            "select r.event from top r, top s"
        )
        assert len(built_ids) == len(set(built_ids)), (
            f"a CTE table was rebuilt: {len(built_ids)} builds for {len(set(built_ids))} distinct CTEs"
        )
        assert len(set(built_ids)) == 3, "all 3 CTEs (base, mid, top) should be built exactly once"

    def test_same_named_ctes_in_different_scopes_do_not_collide(self):
        # Same name, different scopes: keyed by type identity not name, so they must not collide.
        query = (
            "with base as (select event as outer_col from events) "
            "select inner_q.inner_col, base.outer_col "
            "from (with base as (select timestamp as inner_col from events) select inner_col from base) inner_q, base"
        )
        build_ids = self._cte_build_ids(query)
        assert len(build_ids) == 2
        assert len(set(build_ids)) == 2

    @parameterized.expand([(2, 2), (4, 2), (6, 2), (3, 3), (5, 3)])
    def test_cte_chain_built_once(self, depth: int, fanout: int):
        # Each level references the previous `fanout` times; uncached, the base rebuilds fanout**depth times.
        ctes = ["c0 as (select event from events)"]
        for i in range(1, depth):
            refs = ", ".join(f"c{i - 1} a{j}" for j in range(fanout))
            ctes.append(f"c{i} as (select a0.event from {refs})")
        final_refs = ", ".join(f"c{depth - 1} z{j}" for j in range(fanout))
        query = "with " + ", ".join(ctes) + f" select z0.event from {final_refs}"

        build_ids = self._cte_build_ids(query)
        assert len(build_ids) == len(set(build_ids)), (
            f"a CTE table was rebuilt: {len(build_ids)} builds for {len(set(build_ids))} distinct CTEs"
        )
        assert len(set(build_ids)) == depth

    def test_cte_select_star_chain_built_once(self):
        # SELECT * re-expands the upstream columns on every build.
        query = (
            "with base as (select event, timestamp from events), "
            "mid as (select * from base) "
            "select m1.event from mid m1, mid m2"
        )
        build_ids = self._cte_build_ids(query)
        assert len(build_ids) == len(set(build_ids))
        assert len(set(build_ids)) == 2

    def test_shared_base_cte_built_once_across_consumers(self):
        # One base CTE reused by several independent consumers — built once, not once per consumer.
        query = (
            "with base as (select event, timestamp from events), "
            "a as (select base.event from base), "
            "b as (select base.timestamp from base), "
            "c as (select base.event from base) "
            "select a.event, b.timestamp, c.event from a, b, c"
        )
        build_ids = self._cte_build_ids(query)
        assert len(build_ids) == len(set(build_ids))
        assert len(set(build_ids)) == 4

    def test_star_cte_shared_by_union_branches_projects_all_columns(self):
        # Regression: pushdown pruned a `SELECT *` CTE to the first UNION branch's column, and
        # the cached CTE table (built pre-prune) masked the failure into silently broken SQL.
        query = cast(
            ast.SelectSetQuery,
            clone_expr(
                parse_select(
                    "with base as (select * from (select 1 as a, 2 as b, 3 as d)) "
                    "select a as v from base "
                    "union all select b as v from base "
                    "union all select d as v from base"
                ),
                clear_locations=True,
            ),
        )
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(optimizeProjections=True),
        )
        _, prepared = prepare_and_print_ast(query, context, "clickhouse")

        # The single shared CTE must project every column referenced across the branches.
        assert isinstance(prepared, ast.SelectSetQuery)
        first_branch = prepared.initial_select_query
        assert isinstance(first_branch, ast.SelectQuery) and first_branch.ctes is not None
        base_cte = first_branch.ctes["base"].expr
        assert isinstance(base_cte, ast.SelectQuery)
        cte_cols: set[str] = set()
        for col in base_cte.select:
            assert isinstance(col, ast.Alias | ast.Field)
            cte_cols.add(col.alias if isinstance(col, ast.Alias) else str(col.chain[-1]))
        assert cte_cols == {"a", "b", "d"}, f"CTE dropped columns referenced by sibling UNION branches: got {cte_cols}"

    def test_ctes_with_aliases_in_joins(self):
        self.assertEqual(
            self._print_hogql(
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
            ),
            "WITH exposures AS (SELECT event AS person_id, timestamp AS exposure_time FROM events), "
            "conversions AS (SELECT event AS person_id, timestamp AS conversion_time FROM events) "
            "SELECT e.person_id, e.exposure_time, c.conversion_time "
            "FROM exposures AS e LEFT JOIN conversions AS c "
            "ON and(equals(e.person_id, c.person_id), greaterOrEquals(c.conversion_time, e.exposure_time)) "
            "LIMIT 50000",
        )

        self.assertEqual(
            self._print_hogql(
                """
                WITH
                    users AS (SELECT event AS user_id FROM events)
                SELECT
                    users.user_id,
                    u2.user_id
                FROM users
                LEFT JOIN users AS u2 ON users.user_id = u2.user_id
                """
            ),
            "WITH users AS (SELECT event AS user_id FROM events) "
            "SELECT users.user_id, u2.user_id "
            "FROM users LEFT JOIN users AS u2 ON equals(users.user_id, u2.user_id) "
            "LIMIT 50000",
        )

    def test_ctes_with_union_all(self):
        union_printed = self._print_hogql(
            """
                WITH cte1 AS (SELECT 1 AS a)
                SELECT 1 AS a
                UNION ALL
                WITH cte2 AS (SELECT 2 AS a)
                SELECT * FROM cte2
                UNION ALL
                WITH cte1 AS (SELECT 1 AS a)
                SELECT * FROM cte1
                    """
        )

        self.assertEqual(
            union_printed,
            "WITH cte1 AS (SELECT 1 AS a) SELECT 1 AS a LIMIT 50000 UNION ALL WITH cte2 AS (SELECT 2 AS a) SELECT a FROM cte2 LIMIT 50000 UNION ALL WITH cte1 AS (SELECT 1 AS a) SELECT a FROM cte1 LIMIT 50000",
        )

    def test_root_ctes_propagate_to_union_branches(self):
        # Root WITH propagates to all branches; branch-level CTEs shadow root CTEs
        printed = self._print_hogql(
            """
            WITH page_view_stats AS (SELECT 1 AS a)
            SELECT * FROM page_view_stats
            UNION ALL
            WITH purchase_stats AS (SELECT 2 AS a)
            SELECT * FROM page_view_stats
            """
        )
        self.assertEqual(
            printed,
            "WITH page_view_stats AS (SELECT 1 AS a) SELECT a FROM page_view_stats LIMIT 50000 UNION ALL WITH purchase_stats AS (SELECT 2 AS a) SELECT a FROM page_view_stats LIMIT 50000",
        )

    @parameterized.expand(
        [
            ("unused", "WITH number AS n SELECT n FROM numbers(1) UNION ALL SELECT 0"),
            (
                "nested_shadow",
                "WITH number AS n SELECT n FROM numbers(1) UNION ALL SELECT (WITH 1 AS n SELECT n) FROM events",
            ),
            (
                "nested_unused",
                "WITH number AS n SELECT n FROM numbers(1) UNION ALL (SELECT 0 UNION ALL SELECT n FROM numbers(1))",
            ),
            (
                "local_dependency",
                "WITH 1 AS a, (SELECT a)+a AS b SELECT b UNION ALL WITH 2 AS a SELECT b",
            ),
            (
                "nested_local_dependency",
                "WITH 1 AS a, (SELECT a)+a AS b SELECT b UNION ALL WITH (WITH 2 AS b SELECT b) AS a SELECT b",
            ),
            (
                "scalar_subquery_dependency",
                "WITH number AS n, (SELECT n) AS val SELECT val FROM numbers(1) UNION ALL SELECT val FROM numbers(2)",
            ),
        ]
    )
    def test_union_scalar_aliases_only_resolve_in_branches_that_use_them(self, _name: str, query: str):
        resolved = resolve_types(self._select(query), self.context, dialect="clickhouse")
        self.assertIsInstance(resolved.type, ast.SelectSetQueryType)
        self.assertEqual(self.context.errors, [])

    def test_union_scalar_alias_expansion_has_cumulative_limit(self):
        query = (
            "WITH number AS n SELECT n FROM numbers(1) UNION ALL SELECT n FROM numbers(1) "
            "UNION ALL SELECT n FROM numbers(1)"
        )
        with patch("posthog.hogql.compilation.MAX_INHERITED_SCALAR_ALIASES", 1):
            with self.assertRaisesRegex(QueryError, "limit of 1 inherited scalar aliases"):
                resolve_types(self._select(query), self.context, dialect="clickhouse")

    @parameterized.expand([("arithmetic", "+1"), ("alias_only", "")])
    def test_union_scalar_alias_dependency_chain_does_not_use_python_recursion(self, _name: str, operation: str):
        aliases = ["1 AS a0", *(f"a{index - 1}{operation} AS a{index}" for index in range(1, 1100))]
        query = f"WITH {', '.join(aliases)} SELECT toString(a1099) UNION ALL SELECT toString(a1099)"
        resolved = resolve_types(self._select(query), self.context, dialect="clickhouse")
        self.assertIsInstance(resolved.type, ast.SelectSetQueryType)

    def test_parenthesized_union_scalar_override_does_not_escape_its_scope(self):
        # ClickHouse gives the last branch the root `n`, not the nested first branch's `WITH 2 AS n`.
        self.assertEqual(
            self._print_hogql(
                "WITH 1 AS a, a AS n SELECT n UNION ALL ((WITH 2 AS n SELECT n UNION ALL SELECT n) UNION ALL SELECT n)"
            ),
            "WITH 1 AS a, a AS n SELECT n LIMIT 50000 UNION ALL ((WITH 2 AS n SELECT n UNION ALL SELECT n) UNION ALL SELECT n)",
        )

    def test_with_clause_before_parens_select_set(self):
        printed = self._print_hogql("WITH cte AS (SELECT 1 AS a) (SELECT a FROM cte UNION ALL SELECT a FROM cte)")
        self.assertEqual(
            printed,
            "WITH cte AS (SELECT 1 AS a) SELECT a FROM cte LIMIT 50000 UNION ALL SELECT a FROM cte LIMIT 50000",
        )

    def test_ctes_scalar_subquery(self):
        self.assertEqual(
            self._print_hogql("WITH (SELECT 1) AS x SELECT x FROM events"),
            "WITH (SELECT 1) AS x SELECT x FROM events LIMIT 50000",
        )

        self.assertEqual(
            self._print_hogql("WITH (SELECT count() FROM events) AS event_count SELECT event_count FROM events"),
            "WITH (SELECT count() FROM events) AS event_count SELECT event_count FROM events LIMIT 50000",
        )

        self.assertEqual(
            self._print_hogql(
                "WITH params AS (SELECT 1 AS a, 2 AS b), "
                "(SELECT a FROM params) AS val_a, "
                "(SELECT b FROM params) AS val_b "
                "SELECT val_a + val_b FROM events"
            ),
            "WITH params AS (SELECT 1 AS a, 2 AS b), (SELECT a FROM params) AS val_a, (SELECT b FROM params) AS val_b SELECT plus(val_a, val_b) FROM events LIMIT 50000",
        )

    def test_ctes_with_scalar_subquery_column(self):
        # A table CTE that uses a scalar subquery as a SELECT column,
        # then referenced by another CTE — the resolver must unwrap
        # SelectQueryType to determine the column's field type
        self._print_hogql(
            "WITH latest AS (SELECT max(timestamp) AS ts FROM events), "
            "date_info AS ("
            "  SELECT (SELECT ts FROM latest) AS period_end FROM events"
            ") "
            "SELECT d.period_end FROM date_info d CROSS JOIN events e"
        )

    def test_ctes_table_subquery_as_scalar_error(self):
        with self.assertRaises(QueryError) as e:
            self._print_hogql("WITH x AS (SELECT 1) SELECT x FROM events")
        self.assertIn("Cannot use table CTE", str(e.exception))

    @parameterized.expand(
        [
            ("named_like_a_table", "WITH (SELECT 1 AS event) AS events SELECT event FROM events"),
            ("aliased", "WITH (SELECT 1 AS event) AS events SELECT e.event FROM events AS e"),
            ("constant", "WITH 1 AS x SELECT 1 FROM x"),
            ("joined", "WITH (SELECT 1 AS event) AS x SELECT 1 FROM (SELECT 1 AS one) AS o CROSS JOIN x"),
            ("in_subquery", "WITH (SELECT 1 AS event) AS x SELECT 1 FROM (SELECT event FROM x)"),
            ("in_union_branch", "WITH (SELECT 1 AS event) AS x SELECT 1 UNION ALL SELECT event FROM x"),
        ]
    )
    def test_ctes_scalar_as_table_error(self, _name, query):
        with self.assertRaises(QueryError) as e:
            self._print_hogql(query)
        self.assertIn("Cannot use scalar CTE", str(e.exception))

    def test_ctes_in_subquery_for_clickhouse(self):
        # Test that CTEs defined in a subquery remain with that subquery for ClickHouse
        # This is necessary because CTEs get resolved with context-specific JOINs
        # (e.g., person_id triggers events__override LEFT JOIN)

        # Parse and prepare for ClickHouse dialect
        from posthog.hogql.context import HogQLContext
        from posthog.hogql.printer import prepare_and_print_ast

        query_str = "SELECT * FROM (WITH cte1 AS (SELECT 1 AS x) SELECT x FROM cte1) AS source"
        query = self._select(query_str)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)

        # Prepare and print in one go
        sql, prepared = prepare_and_print_ast(query, context, "clickhouse")

        # Verify the subquery still has its CTE
        assert isinstance(prepared, ast.SelectQuery)
        assert prepared.select_from is not None
        assert isinstance(prepared.select_from, ast.JoinExpr)
        assert isinstance(prepared.select_from.table, ast.SelectQuery)
        subquery = prepared.select_from.table
        assert subquery.ctes is not None
        assert "cte1" in subquery.ctes

        # The CTE should appear inside the subquery parentheses in the SQL
        assert "WITH cte1 AS" in sql
        assert "FROM (WITH cte1 AS" in sql  # CTE is inside the subquery parentheses
        assert ") AS source" in sql  # Subquery is aliased as source

    def test_ctes_in_subquery_prevent_name_conflicts(self):
        # Test that CTEs in nested scopes can have the same name without conflict
        # since they're not hoisted
        query_str = (
            "WITH cte1 AS (SELECT 1 AS a) "
            "SELECT source.b, cte1.a FROM (WITH cte1 AS (SELECT 2 AS b) SELECT b FROM cte1) AS source, cte1"
        )

        # This should not raise an error since CTEs are in different scopes
        result = self._print_hogql(query_str)
        # Both CTEs should be present in the output
        assert "cte1" in result
        # The outer CTE and inner CTE should both exist
        assert "WITH cte1 AS (SELECT 1 AS a)" in result
        assert "(WITH cte1 AS (SELECT 2 AS b)" in result

    def test_ctes_with_person_id_in_subquery(self):
        # Test that mimics the experiment query structure where a CTE references person_id
        # and the query gets wrapped as a subquery. This tests that events__override JOIN
        # is added correctly within the CTE's scope.
        from posthog.hogql.printer import prepare_and_print_ast

        # Build a query with a CTE that references person_id, then wrap it
        query_str = """
            SELECT * FROM (
                WITH exposures AS (
                    SELECT person_id AS entity_id, event
                    FROM events
                    WHERE team_id = 1
                )
                SELECT entity_id FROM exposures
            ) AS source
        """
        query = self._select(query_str)

        # Prepare and print in one go
        sql, prepared = prepare_and_print_ast(query, self.context, "clickhouse")

        # Check that the subquery has the CTE
        assert isinstance(prepared, ast.SelectQuery)
        assert prepared.select_from is not None
        assert isinstance(prepared.select_from, ast.JoinExpr)
        assert isinstance(prepared.select_from.table, ast.SelectQuery)
        subquery = prepared.select_from.table
        assert subquery.ctes is not None
        assert "exposures" in subquery.ctes

        # The CTE should be in the subquery
        assert "FROM (WITH exposures AS" in sql or "FROM (\n    WITH exposures AS" in sql.replace("  ", " ")

        # The CTE should have the events__override LEFT JOIN
        # (The resolver automatically adds this when it sees person_id references)
        assert "events__override" in sql
        assert "LEFT" in sql.upper()

    @parameterized.expand(
        [
            (
                "cte",
                "WITH my_table AS (SELECT 1 AS a) SELECT q1.a FROM my_table AS q1 INNER JOIN my_table AS q2 USING a",
            ),
            ("table", "SELECT q1.event FROM events AS q1 INNER JOIN events AS q2 USING event"),
        ],
    )
    def test_join_using_desugars_to_on(self, _name: str, query: str):
        node = self._select(query)
        node = resolve_types(node, self.context, dialect="clickhouse")
        assert isinstance(node, ast.SelectQuery)
        assert isinstance(node.select_from, ast.JoinExpr)
        assert isinstance(node.select_from.next_join, ast.JoinExpr)
        constraint = node.select_from.next_join.constraint
        assert isinstance(constraint, ast.JoinConstraint)
        assert constraint.constraint_type == "ON"
        assert isinstance(constraint.expr, ast.CompareOperation)
        assert constraint.expr.op == ast.CompareOperationOp.Eq

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_asterisk_expander_table(self):
        self.setUp()  # rebuild self.database with PERSON_ON_EVENTS_OVERRIDE=False
        node = self._select("select * from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_asterisk_expander_table_alias(self):
        self.setUp()  # rebuild self.database with PERSON_ON_EVENTS_OVERRIDE=False
        node = self._select("select * from events e")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_asterisk_expander_subquery(self):
        node = self._select("select * from (select 1 as a, 2 as b)")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_asterisk_expander_hidden_field(self):
        self.database.get_table("events").fields["hidden_field"] = ExpressionField(
            name="hidden_field", hidden=True, expr=ast.Field(chain=["event"])
        )
        node = self._select("select * from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_expression_field_type_scope(self):
        self.database.get_table("events").fields["some_expr"] = ExpressionField(
            name="some_expr", expr=ast.Field(chain=["properties"]), isolate_scope=True
        )
        self.database.get_table("persons").fields["some_expr"] = ExpressionField(
            name="some_expr", expr=ast.Field(chain=["properties"]), isolate_scope=True
        )

        node = self._select("select e.some_expr, p.some_expr from events e left join persons p on e.uuid = p.id")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_asterisk_expander_subquery_alias(self):
        node = self._select("select x.* from (select 1 as a, 2 as b) x")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_asterisk_expander_from_subquery_table(self):
        self.setUp()  # rebuild self.database with PERSON_ON_EVENTS_OVERRIDE=False
        node = self._select("select * from (select * from events)")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    def test_asterisk_expander_multiple_table_error(self):
        node = self._select("select * from (select 1 as a, 2 as b) x left join (select 1 as a, 2 as b) y on x.a = y.a")
        with self.assertRaises(QueryError) as e:
            resolve_types(node, self.context, dialect="clickhouse")
        self.assertEqual(
            str(e.exception),
            "Cannot use '*' without table name when there are multiple tables in the query",
        )

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_asterisk_expander_multiple_table_with_scope(self):
        node = self._select(
            "select x.* from (select 1 as a, 2 as b) x left join (select 1 as a, 2 as b) y on x.a = y.a"
        )
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_asterisk_expander_multiple_base_table_with_scope(self):
        node = self._select("select e.* from session_replay_events e join sessions s on s.session_id=e.session_id")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_asterisk_expander_select_union(self):
        self.setUp()  # rebuild self.database with PERSON_ON_EVENTS_OVERRIDE=False
        node = self._select("select * from (select * from events union all select * from events)")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        assert pretty_dataclasses(node) == self.snapshot

    @parameterized.expand(
        [
            ("regex", "select COLUMNS('time') from events", ["timestamp"]),
            ("regex_caret", "select COLUMNS('^event$') from events", ["event"]),
            ("list", "select COLUMNS(event, timestamp) from events", ["event", "timestamp"]),
            ("subquery", "select COLUMNS('a') from (select 1 as a1, 2 as a2, 3 as b1)", ["a1", "a2"]),
        ]
    )
    def test_columns_expr_resolves(self, _name: str, query: str, expected_names: list[str]):
        node = self._select(query)
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        column_names = [
            col.type.name if isinstance(col.type, ast.FieldType) else cast(ast.Alias, col).alias for col in node.select
        ]
        assert sorted(column_names) == sorted(expected_names)

    def test_columns_expr_no_match_raises(self):
        node = self._select("select COLUMNS('^nonexistent_xyz$') from events")
        with self.assertRaises(QueryError) as e:
            resolve_types(node, self.context, dialect="clickhouse")
        assert "No columns matched" in str(e.exception)

    def test_columns_expr_subquery(self):
        node = self._select("select COLUMNS('a') from (select 1 as a1, 2 as a2, 3 as b1)")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        column_names = [
            col.type.name if isinstance(col.type, ast.FieldType) else cast(ast.Alias, col).alias for col in node.select
        ]
        assert sorted(column_names) == ["a1", "a2"]

    @parameterized.expand(
        [
            (
                "regex",
                "select coalesce(*COLUMNS('a')) from (select 1 as a1, 2 as a2, 3 as b1)",
                "coalesce",
                ["a1", "a2"],
            ),
            (
                "list",
                "select coalesce(*COLUMNS(event, timestamp)) from events",
                "coalesce",
                ["event", "timestamp"],
            ),
        ]
    )
    def test_spread_columns_in_function_call(self, _name, query, expected_fn, expected_args):
        node = self._select(query)
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        call = node.select[0]
        assert isinstance(call, ast.Call)
        assert call.name == expected_fn
        assert len(call.args) == len(expected_args)
        arg_names = [
            arg.type.name if isinstance(arg.type, ast.FieldType) else arg.type.alias
            for arg in call.args
            if isinstance(arg.type, (ast.FieldType, ast.FieldAliasType))
        ]
        assert sorted(arg_names) == sorted(expected_args)

    @parameterized.expand(
        [
            (
                "top_level",
                "select *COLUMNS('^event$') from events",
                "*COLUMNS",
            ),
            (
                "no_match",
                "select coalesce(*COLUMNS('^nonexistent$')) from events",
                "No columns matched",
            ),
        ]
    )
    def test_spread_columns_raises(self, _name, query, expected_msg):
        with self.assertRaises(QueryError) as e:
            node = self._select(query)
            resolve_types(node, self.context, dialect="clickhouse")
        assert expected_msg in str(e.exception)

    def test_lambda_parent_scope(self):
        # does not raise
        node = self._select("select timestamp, arrayMap(x -> x + timestamp, [2]) as am from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        # found a type
        lambda_type: ast.SelectQueryType = cast(
            ast.SelectQueryType, cast(ast.Call, cast(ast.Alias, node.select[1]).expr).args[0].type
        )
        self.assertEqual(lambda_type.parent, node.type)
        self.assertEqual(list(lambda_type.aliases.keys()), ["x"])
        assert isinstance(lambda_type.parent, ast.SelectQueryType)
        self.assertEqual(list(lambda_type.parent.columns.keys()), ["timestamp", "am"])

    def test_field_traverser_double_dot(self):
        # Create a condition where we want to ".." out of "events.poe." to get to a higher level prop
        self.database.get_table("events").fields["person"] = FieldTraverser(chain=["poe"])
        assert isinstance(self.database.get_table("events").fields["poe"], Table)
        self.database.get_table("events").fields["poe"].fields["id"] = FieldTraverser(chain=["..", "pdi", "person_id"])  # type: ignore
        self.database.get_table("events").fields["poe"].fields["created_at"] = FieldTraverser(  # type: ignore
            chain=["..", "pdi", "person", "created_at"]
        )
        self.database.get_table("events").fields["poe"].fields["properties"] = StringJSONDatabaseField(  # type: ignore
            name="person_properties", nullable=False
        )

        node = self._select(
            "SELECT event, person.id, person.properties, person.created_at, poe.id, poe.created_at FROM events"
        )
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        # all columns resolve to a type in the end
        assert cast(ast.FieldType, node.select[0].type).resolve_database_field(self.context) == StringDatabaseField(
            name="event",
            array=None,
            nullable=False,
            description="Event name, e.g. '$pageview' or 'purchase'. Autocapture/PostHog events are prefixed with '$'.",
        )
        assert cast(ast.FieldType, node.select[1].type).resolve_database_field(self.context) == UUIDDatabaseField(
            name="person_id",
            array=None,
            nullable=False,
            description="Resolved person this distinct_id belongs to; matches `persons.id`.",
        )
        assert cast(ast.FieldType, node.select[2].type).resolve_database_field(self.context) == StringJSONDatabaseField(
            name="person_properties", nullable=False
        )
        assert cast(ast.FieldType, node.select[3].type).resolve_database_field(self.context) == DateTimeDatabaseField(
            name="created_at",
            array=None,
            nullable=False,
            description="When the person was first seen by PostHog.",
        )
        for person_index, poe_index in ((1, 4), (3, 5)):
            assert cast(ast.FieldType, node.select[poe_index].type).resolve_database_field(self.context) == cast(
                ast.FieldType, node.select[person_index].type
            ).resolve_database_field(self.context)

        with self.assertRaises(QueryError):
            resolve_types(self._select("SELECT event.`..`.uuid FROM events"), self.context, dialect="clickhouse")

    @parameterized.expand(
        [
            ("direct_virtual", "SELECT poe.`..` FROM events"),
            ("qualified_virtual", "SELECT events.poe.`..` FROM events"),
            ("traverser", "SELECT person.`..` FROM events"),
        ]
    )
    def test_field_traverser_trailing_double_dot(self, _name, query):
        with self.assertRaisesRegex(QueryError, "Expected a field after '\\.\\.'"):
            resolve_types(self._select(query), self.context, dialect="clickhouse")

    def test_visit_hogqlx_tag(self):
        node = self._select("select event from <HogQLQuery query='select event from events' />")
        assert isinstance(node, ast.SelectQuery)
        node = resolve_types(node, self.context, dialect="clickhouse")
        assert isinstance(node.select_from, ast.JoinExpr)
        table_node = node.select_from.table
        assert table_node is not None
        expected = ast.SelectQuery(
            select=[ast.Alias(hidden=True, alias="event", expr=ast.Field(chain=["event"]))],
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
        )
        assert cast(ast.SelectQuery, clone_expr(table_node, clear_types=True)) == expected

    def test_visit_hogqlx_tag_alias(self):
        node = self._select("select event from <HogQLQuery query='select event from events' /> a")
        assert isinstance(node, ast.SelectQuery)
        node = resolve_types(node, self.context, dialect="clickhouse")
        assert isinstance(node.select_from, ast.JoinExpr)
        assert node.select_from.alias == "a"

    def test_visit_hogqlx_tag_source(self):
        query = """
            select id, email from (
                <ActorsQuery
                    select={['id', 'properties.email as email']}
                    source={
                        <HogQLQuery query='select distinct person_id from events' />
                    }
                />
            )
        """
        node = cast(ast.SelectQuery, resolve_types(self._select(query), self.context, dialect="hogql"))
        hogql = print_prepared_ast(node, HogQLContext(team_id=self.team.pk, enable_select_queries=True), "hogql")
        expected = (
            "SELECT id, email FROM "
            "(SELECT id, properties.email AS email FROM "
            "(SELECT DISTINCT person_id FROM events) "
            "AS source INNER JOIN "
            "persons ON and(equals(persons.id, source.person_id), globalIn(persons.id, "
            "(SELECT source.person_id FROM (SELECT DISTINCT person_id FROM events) AS source))) ORDER BY id ASC) "
            f"LIMIT {MAX_SELECT_RETURNED_ROWS}"
        )

        assert hogql == expected

    def test_visit_hogqlx_recording_button(self):
        node = self._select("select <RecordingButton sessionId={'12345-6789'} />")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        expected = ast.SelectQuery(
            select=[
                ast.Tuple(
                    exprs=[
                        ast.Constant(value="__hx_tag"),
                        ast.Constant(value="RecordingButton"),
                        ast.Constant(value="sessionId"),
                        ast.Constant(value="12345-6789"),
                    ]
                )
            ],
        )
        assert clone_expr(node, clear_types=True) == expected

    def test_visit_hogqlx_explain_csp_report(self):
        node = self._select(
            "select <ExplainCSPReport properties={{'violated_directive': 'script-src', 'original_policy': 'script-src https://example.com'}} />"
        )
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        expected = ast.SelectQuery(
            select=[
                ast.Tuple(
                    exprs=[
                        ast.Constant(value="__hx_tag"),
                        ast.Constant(value="ExplainCSPReport"),
                        ast.Constant(value="properties"),
                        ast.Tuple(
                            exprs=[
                                ast.Constant(value="__hx_tag"),
                                ast.Constant(value="__hx_obj"),
                                ast.Constant(value="violated_directive"),
                                ast.Constant(value="script-src"),
                                ast.Constant(value="original_policy"),
                                ast.Constant(value="script-src https://example.com"),
                            ]
                        ),
                    ]
                ),
            ]
        )
        actual = clone_expr(node, clear_types=True)
        assert actual == expected, f"\nExpected:\n{expected}\n\nActual:\n{actual}"

    def test_visit_hogqlx_sparkline(self):
        node = self._select("select <Sparkline data={[1,2,3]} />")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        expected = ast.SelectQuery(
            select=[
                ast.Tuple(
                    exprs=[
                        ast.Constant(value="__hx_tag"),
                        ast.Constant(value="Sparkline"),
                        ast.Constant(value="data"),
                        ast.Tuple(
                            exprs=[
                                ast.Constant(value=1),
                                ast.Constant(value=2),
                                ast.Constant(value=3),
                            ]
                        ),
                    ]
                )
            ],
        )
        assert clone_expr(node, clear_types=True) == expected

    def test_visit_hogqlx_object(self):
        node = self._select("select {'key': {'key': 'value'}}")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        expected = ast.SelectQuery(
            select=[
                ast.Tuple(
                    exprs=[
                        ast.Constant(value="__hx_tag"),
                        ast.Constant(value="__hx_obj"),
                        ast.Constant(value="key"),
                        ast.Tuple(
                            exprs=[
                                ast.Constant(value="__hx_tag"),
                                ast.Constant(value="__hx_obj"),
                                ast.Constant(value="key"),
                                ast.Constant(value="value"),
                            ]
                        ),
                    ]
                )
            ],
        )
        assert clone_expr(node, clear_types=True) == expected

    def _assert_first_columm_is_type(self, node: ast.SelectQuery, type: ast.ConstantType):
        column_type = node.select[0].type
        assert column_type is not None
        assert column_type.resolve_constant_type(self.context) == type

    def test_types_pass_outside_subqueries_two_levels(self):
        node: ast.SelectQuery = self._select("select event from (select event from events)")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        assert node.select_from is not None
        assert node.select_from.table is not None

        self._assert_first_columm_is_type(cast(ast.SelectQuery, node.select_from.table), ast.StringType(nullable=False))
        self._assert_first_columm_is_type(node, ast.StringType(nullable=False))

    def test_types_pass_outside_subqueries_three_levels(self):
        node: ast.SelectQuery = self._select("select event from (select event from (select event from events))")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        assert node.select_from is not None
        assert node.select_from.table is not None

        self._assert_first_columm_is_type(cast(ast.SelectQuery, node.select_from.table), ast.StringType(nullable=False))
        self._assert_first_columm_is_type(node, ast.StringType(nullable=False))

    def test_arithmetic_types(self):
        node: ast.SelectQuery = self._select("select 1 + 2 as key from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.IntegerType(nullable=False))

        node = self._select("select key from (select 1 + 2 as key from events)")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.IntegerType(nullable=False))

        node = self._select("select 1.0 + 2.0 as key from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.FloatType(nullable=False))

        node = self._select("select 100 + 2.0 as key from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.FloatType(nullable=False))

        node = self._select("select 1.0 + 200 as key from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.FloatType(nullable=False))

        # a duration typed as DateTime brings back the toTimeZone wrap that fails with code 43
        node = self._select("select timestamp - timestamp as key from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.FloatType(nullable=False))

        # Int32 days, where Float would lose divideDecimal on a division of a decimal branch
        node = self._select("select toDate(timestamp) - toDate(timestamp) as key from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.IntegerType(nullable=False))

        node = self._select("select timestamp - 1 as key from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.DateTimeType(nullable=False))

    def test_boolean_types(self):
        node: ast.SelectQuery = self._select("select true and false as key from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.BooleanType(nullable=False))

        node = self._select("select key from (select true or false as key from events)")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.BooleanType(nullable=False))

    def test_compare_types(self):
        node: ast.SelectQuery = self._select("select 1 < 2 from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.BooleanType(nullable=False))

        node = self._select("select key from (select 3 = 4 as key from events)")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.BooleanType(nullable=False))

        node = self._select("select key from (select 3 = null as key from events)")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.BooleanType(nullable=False))

    def test_function_types(self):
        node: ast.SelectQuery = self._select("select abs(3) from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.IntegerType(nullable=False))

        node = self._select("select plus(1, 2) from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.IntegerType(nullable=False))

    @parameterized.expand(
        [
            ("year", ast.DateType),
            ("quarter", ast.DateType),
            ("month", ast.DateType),
            ("week", ast.DateType),
            ("day", ast.DateTimeType),
            ("hour", ast.DateTimeType),
            ("minute", ast.DateTimeType),
            ("second", ast.DateTimeType),
        ]
    )
    def test_date_trunc_return_type(self, unit, expected_type):
        node = self._select(f"select dateTrunc('{unit}', timestamp) from events")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, expected_type(nullable=False))

    def test_assume_not_null_type(self):
        node = self._select(f"SELECT assumeNotNull(toDateTime('2020-01-01 00:00:00'))")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        [selected] = node.select
        assert isinstance(selected.type, ast.CallType)
        assert selected.type.return_type == ast.DateTimeType(nullable=False)

    def test_assume_not_null_with_unknown_arg_type(self):
        # When the inner function has no signatures (returns UnknownType), assumeNotNull should still force nullable=False
        node = self._select("SELECT assumeNotNull(formatReadableSize(1024))")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        [selected] = node.select
        assert isinstance(selected.type, ast.CallType)
        assert selected.type.return_type.nullable is False

    @parameterized.expand(
        [
            ("toNullable('hello')", ""),
            ("toNullable(event)", "FROM events"),
            ("nullIf(event, '')", "FROM events"),
        ],
    )
    def test_nullable_functions_force_nullable_true(self, expr, from_clause):
        node = self._select(f"SELECT {expr} {from_clause}".strip())
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        [selected] = node.select
        assert isinstance(selected.type, ast.CallType)
        assert selected.type.return_type.nullable is True

    def test_interval_type_arithmetic(self):
        operators = ["+", "-"]
        granularites = ["Second", "Minute", "Hour", "Day", "Week", "Month", "Quarter", "Year"]
        exprs = []
        for granularity in granularites:
            for operator in operators:
                exprs.append(f"timestamp {operator} toInterval{granularity}(1)")

        node = self._select(f"""SELECT {",".join(exprs)} FROM events""")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        assert len(node.select) == len(exprs)
        for selected in node.select:
            assert selected.type == ast.DateTimeType(nullable=False)

    def test_recording_button_tag(self):
        node: ast.SelectQuery = self._select(
            "select <RecordingButton sessionId={'12345'} recordingStatus={'active'} />"
        )
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        node2 = self._select("select recordingButton('12345', 'active')")
        node2 = cast(ast.SelectQuery, resolve_types(node2, self.context, dialect="clickhouse"))
        assert node == node2

    def test_explain_csp_report_tag(self):
        node: ast.SelectQuery = self._select(
            "select <ExplainCSPReport properties={{'violated_directive': 'script-src', 'original_policy': 'script-src https://example.com'}} />"
        )
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        node2 = self._select(
            "select explainCSPReport({'violated_directive': 'script-src', 'original_policy': 'script-src https://example.com'})"
        )
        node2 = cast(ast.SelectQuery, resolve_types(node2, self.context, dialect="clickhouse"))
        assert node == node2

    def test_sparkline_tag(self):
        node: ast.SelectQuery = self._select("select <Sparkline data={[1,2,3]} />")
        node = cast(ast.SelectQuery, resolve_types(node, self.context, dialect="clickhouse"))

        node2 = self._select("select sparkline((1,2,3))")
        node2 = cast(ast.SelectQuery, resolve_types(node2, self.context, dialect="clickhouse"))
        assert node == node2

    def test_globals(self):
        context = HogQLContext(
            team_id=self.team.pk, database=self.database, globals={"globalVar": 1}, enable_select_queries=True
        )
        node: ast.SelectQuery = self._select("select globalVar from events")
        node = cast(ast.SelectQuery, resolve_types(node, context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.IntegerType(nullable=False))
        assert isinstance(node.select[0], ast.Constant)
        assert node.select[0].value == 1
        query = print_prepared_ast(node, context, "hogql")
        assert "SELECT 1 FROM events LIMIT " in query

    def test_globals_nested(self):
        context = HogQLContext(
            team_id=self.team.pk,
            database=self.database,
            globals={"globalVar": {"nestedVar": "banana"}},
            enable_select_queries=True,
        )
        node: ast.SelectQuery = self._select("select globalVar.nestedVar from events")
        node = cast(ast.SelectQuery, resolve_types(node, context, dialect="clickhouse"))
        self._assert_first_columm_is_type(node, ast.StringType(nullable=False))
        assert isinstance(node.select[0], ast.Constant)
        assert node.select[0].value == "banana"
        query = print_prepared_ast(node, context, "hogql")
        assert "SELECT 'banana' FROM events LIMIT " in query

    def test_globals_nested_error(self):
        context = HogQLContext(
            team_id=self.team.pk, database=self.database, globals={"globalVar": 1}, enable_select_queries=True
        )
        node: ast.SelectQuery = self._select("select globalVar.nested from events")
        with self.assertRaises(QueryError) as ctx:
            node = cast(ast.SelectQuery, resolve_types(node, context, dialect="clickhouse"))
        self.assertEqual(str(ctx.exception), "Cannot resolve field: globalVar.nested")

    def test_property_access_with_arrays_zero_index_error(self):
        query = f"SELECT properties.something[0] FROM events"
        context = HogQLContext(
            team_id=self.team.pk, database=self.database, globals={"globalVar": 1}, enable_select_queries=True
        )
        with self.assertRaisesMessage(
            QueryError,
            "SQL indexes start from one, not from zero. E.g: array[1]",
        ):
            node: ast.SelectQuery = self._select(query)
            resolve_types(node, context, dialect="clickhouse")

    def test_property_access_with_tuples_zero_index_error(self):
        query = f"SELECT properties.something.0 FROM events"
        context = HogQLContext(
            team_id=self.team.pk, database=self.database, globals={"globalVar": 1}, enable_select_queries=True
        )
        with self.assertRaisesMessage(
            QueryError,
            "SQL indexes start from one, not from zero. E.g: array.1",
        ):
            node: ast.SelectQuery = self._select(query)
            resolve_types(node, context, dialect="clickhouse")

    def test_nested_table_name(self):
        table_group = TableNode(
            children={
                "nested": TableNode(
                    name="nested",
                    children={"events": TableNode(name="events", table=EventsTable())},
                )
            },
        )
        self.database.tables.merge_with(table_group)

        query = "SELECT * FROM nested.events"
        resolve_types(self._select(query), self.context, dialect="hogql")

    def test_deeply_nested_table_name(self):
        table_group = TableNode(
            children={
                "very": TableNode(
                    name="very",
                    children={
                        "deeply": TableNode(
                            name="deeply",
                            children={
                                "nested": TableNode(
                                    name="nested",
                                    children={"events": TableNode(name="events", table=EventsTable())},
                                )
                            },
                        )
                    },
                )
            },
        )
        self.database.tables.merge_with(table_group)

        query = "SELECT * FROM very.deeply.nested.events"
        resolve_types(self._select(query), self.context, dialect="hogql")

    def test_nested_table_on_existing_table(self):
        table_group = TableNode(
            children={
                "events": TableNode(
                    name="events",
                    table=EventsTable(),
                    children={"copy": TableNode(name="copy", table=EventsTable())},
                )
            },
        )
        self.database.tables.merge_with(table_group)

        query = "SELECT * FROM events"
        resolve_types(self._select(query), self.context, dialect="hogql")

        query = "SELECT * FROM events.copy"
        resolve_types(self._select(query), self.context, dialect="hogql")

    @parameterized.expand(
        [
            ("dotted_qualifier", ["models", "a"], "SELECT models.a.event FROM models.a"),
            ("backquoted_qualifier", ["models", "a"], "SELECT `models.a`.event FROM models.a"),
            ("three_segment_qualifier", ["models", "marts", "a"], "SELECT models.marts.a.event FROM models.marts.a"),
            ("explicit_alias_still_wins", ["models", "a"], "SELECT a.event FROM models.a AS a"),
        ]
    )
    def test_column_qualified_by_nested_table_name(self, _name: str, chain: list[str], query: str) -> None:
        self.database.tables.add_child(TableNode.create_nested_for_chain(chain, EventsTable()))

        resolved = cast(ast.SelectQuery, resolve_types(self._select(query), self.context, dialect="hogql"))

        expr = resolved.select[0]
        field_type = expr.type.type if isinstance(expr.type, ast.FieldAliasType) else expr.type
        assert isinstance(field_type, ast.FieldType)
        assert field_type.name == "event"

    def test_lambda_scope(self):
        query = "SELECT arrayMap(a -> e.timestamp, [1]) as a FROM events e"
        resolve_types(self._select(query), self.context, dialect="hogql")
        resolve_types(self._select(query), self.context, dialect="clickhouse")

    def test_lambda_scope_mixed_scopes(self):
        query = "SELECT arrayMap(a -> concat(a, e.event), ['str']) FROM events e"
        resolve_types(self._select(query), self.context, dialect="hogql")
        resolve_types(self._select(query), self.context, dialect="clickhouse")

    def test_virtual_property_mapping(self):
        queries = [
            (
                "groups virtual prop",
                "SELECT properties.$virt_revenue FROM groups ORDER BY key ASC",
                ["$virt_revenue"],
            ),
            (
                "persons virtual prop from events",
                "SELECT person.properties.$virt_revenue FROM events",
                ["person", "$virt_revenue"],
            ),
            (
                "regular props are not affected",
                "SELECT properties.regular_prop FROM events",
                ["properties", "regular_prop"],
            ),
        ]
        for msg, query, expected_chain in queries:
            with self.subTest(msg):
                expr = self._select(query)
                resolved_expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))

                revenue_field = resolved_expr.select[0]
                assert isinstance(revenue_field, ast.Alias)
                assert isinstance(revenue_field.expr, ast.Field)
                chain = revenue_field.expr.chain
                assert chain == expected_chain

    def test_cte_column_name_list_resolves_columns(self):
        expr = self._select("WITH stats(a, b) AS (SELECT 'x', 'y') SELECT a, b FROM stats")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))

        # The resolved CTE's inner select should have the column names from the list
        assert resolved.ctes is not None
        cte = resolved.ctes["stats"]
        assert isinstance(cte.expr, ast.SelectQuery)
        assert isinstance(cte.expr.type, ast.SelectQueryType)
        assert list(cte.expr.type.columns.keys()) == ["a", "b"]

    def test_cte_column_name_list_overrides_existing_aliases(self):
        expr = self._select(
            "WITH stats(a, b) AS (SELECT event AS orig_a, timestamp AS orig_b FROM events) SELECT a, b FROM stats"
        )
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))

        assert resolved.ctes is not None
        cte = resolved.ctes["stats"]
        assert isinstance(cte.expr, ast.SelectQuery)
        assert isinstance(cte.expr.type, ast.SelectQueryType)
        assert list(cte.expr.type.columns.keys()) == ["a", "b"]

    def test_cte_column_name_list_qualified_access(self):
        expr = self._select("WITH stats(a, b) AS (SELECT 'x', 'y') SELECT stats.a, stats.b FROM stats")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))

        assert len(resolved.select) == 2
        for i, name in enumerate(["a", "b"]):
            col = resolved.select[i]
            assert isinstance(col, ast.Alias)
            assert col.alias == name
            assert isinstance(col.expr, ast.Field)
            assert isinstance(col.expr.type, ast.FieldType)
            assert col.expr.type.name == name

    def test_cte_column_name_list_mismatch(self):
        query = "WITH stats (a, b, c) AS (SELECT 'a', 'b') SELECT a FROM stats"
        with self.assertRaisesMessage(
            QueryError,
            "CTE 'stats' has 2 column(s) but 3 column name(s) were provided",
        ):
            resolve_types(self._select(query), self.context, dialect="postgres")

        query = "WITH stats (a) AS (SELECT 'a', 'b') SELECT a FROM stats"
        with self.assertRaisesMessage(
            QueryError,
            "CTE 'stats' has 2 column(s) but 1 column name(s) were provided",
        ):
            resolve_types(self._select(query), self.context, dialect="postgres")

    def test_cte_column_name_list_union_all_resolves_columns(self):
        expr = self._select("WITH stats(a, b) AS (SELECT 'x', 'y' UNION ALL SELECT 'p', 'q') SELECT a, b FROM stats")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))

        assert resolved.ctes is not None
        cte = resolved.ctes["stats"]
        assert isinstance(cte.expr, ast.SelectSetQuery)
        assert isinstance(cte.expr.type, ast.SelectSetQueryType)
        first_type = cte.expr.type.types[0]
        while isinstance(first_type, ast.SelectSetQueryType):
            first_type = first_type.types[0]
        assert list(first_type.columns.keys()) == ["a", "b"]

    @parameterized.expand(
        [
            (
                "too_many",
                "WITH stats (a, b, c) AS (SELECT 'x', 'y' UNION ALL SELECT 'p', 'q') SELECT a FROM stats",
                2,
                3,
            ),
            ("too_few", "WITH stats (a) AS (SELECT 'x', 'y' UNION ALL SELECT 'p', 'q') SELECT a FROM stats", 2, 1),
        ]
    )
    def test_cte_column_name_list_union_all_mismatch(self, _name, query, n_cols, n_names):
        with self.assertRaisesMessage(
            QueryError,
            f"CTE 'stats' has {n_cols} column(s) but {n_names} column name(s) were provided",
        ):
            resolve_types(self._select(query), self.context, dialect="postgres")

    def test_cte_using_key_valid_with_column_list(self):
        expr = self._select("WITH x(a, b) USING KEY (a) AS (SELECT 'hello' AS a, 'world' AS b) SELECT * FROM x")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert resolved.ctes is not None
        assert resolved.ctes["x"].using_key == ["a"]

    def test_cte_using_key_valid_without_column_list(self):
        expr = self._select("WITH stats USING KEY (event) AS (SELECT event, timestamp FROM events) SELECT * FROM stats")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert resolved.ctes is not None
        assert resolved.ctes["stats"].using_key == ["event"]

    def test_cte_using_key_invalid_column_with_column_list(self):
        with self.assertRaisesMessage(QueryError, "USING KEY column(s) 'd' not found in CTE 'x'"):
            resolve_types(
                self._select("WITH x(a, b, c) USING KEY (d) AS (SELECT 1, 2, 3) SELECT * FROM x"),
                self.context,
                dialect="postgres",
            )

    def test_cte_using_key_invalid_column_without_column_list(self):
        with self.assertRaisesMessage(QueryError, "USING KEY column(s) 'nonexistent' not found in CTE 'stats'"):
            resolve_types(
                self._select(
                    "WITH stats USING KEY (nonexistent) AS (SELECT event, timestamp FROM events) SELECT * FROM stats"
                ),
                self.context,
                dialect="postgres",
            )

    def test_values_query_basic(self):
        expr = self._select("SELECT * FROM (VALUES (1, 'a'), (2, 'b')) AS v (id, name)")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select_from, ast.JoinExpr)
        assert isinstance(expr.select_from.type, ast.SelectQueryAliasType)
        assert expr.select_from.alias == "v"
        assert isinstance(expr.select_from.type.select_query_type, ast.SelectQueryType)
        columns = expr.select_from.type.select_query_type.columns
        assert "id" in columns
        assert "name" in columns

    def test_values_query_default_column_names(self):
        expr = self._select("SELECT * FROM (VALUES (1, 'a')) AS v")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select_from, ast.JoinExpr)
        assert isinstance(expr.select_from.table, ast.ValuesQuery)
        assert expr.select_from.table.type is not None
        columns = expr.select_from.table.type.columns
        assert "col0" in columns
        assert "col1" in columns

    def test_values_query_row_length_mismatch(self):
        with self.assertRaisesMessage(QueryError, "VALUES row 2 has 1 columns, expected 2"):
            expr = self._select("SELECT * FROM (VALUES (1, 'a'), (2)) AS v")
            resolve_types(expr, self.context, dialect="postgres")

    def test_values_query_alias_column_count_mismatch(self):
        with self.assertRaisesMessage(QueryError, "VALUES has 2 column(s) but 3 column name(s) were provided"):
            expr = self._select("SELECT * FROM (VALUES (1, 'a')) AS v (id, name, extra)")
            resolve_types(expr, self.context, dialect="postgres")

    def test_unpivot_basic_resolves(self):
        expr = self._select(
            "SELECT field_name, field_value, distinct_id FROM events UNPIVOT (field_value FOR field_name IN (event))"
        )
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select_from, ast.JoinExpr)
        assert isinstance(expr.select_from.table, ast.UnpivotExpr)
        assert isinstance(expr.select_from.type, ast.SelectQueryType)

        columns = expr.select_from.type.columns
        assert "field_name" in columns
        assert "field_value" in columns
        assert "distinct_id" in columns
        assert "event" not in columns

        for column in expr.select:
            field = column.expr if isinstance(column, ast.Alias) else column
            assert isinstance(field, ast.Field)
            assert isinstance(field.type, ast.FieldType)

    def test_unpivot_non_postgres_dialect_error(self):
        with self.assertRaisesMessage(QueryError, "UNPIVOT is not allowed in clickhouse dialect"):
            expr = self._select(
                "SELECT field_name, field_value FROM events UNPIVOT (field_value FOR field_name IN (event))"
            )
            resolve_types(expr, self.context, dialect="clickhouse")

    def test_unpivot_non_identifier_output_columns_error(self):
        with self.assertRaisesMessage(QueryError, "UNPIVOT columns must be identifiers"):
            expr = self._select("SELECT * FROM events UNPIVOT (field_value + 1 FOR field_name IN (event))")
            resolve_types(expr, self.context, dialect="postgres")

    def test_unpivot_unknown_in_column_error(self):
        with self.assertRaisesMessage(QueryError, 'UNPIVOT value column "does_not_exist" was not found'):
            expr = self._select("SELECT * FROM events UNPIVOT (field_value FOR field_name IN (does_not_exist))")
            resolve_types(expr, self.context, dialect="postgres")

    def test_pivot_basic_resolves(self):
        expr = self._select("SELECT 1 FROM events PIVOT (count() FOR event IN ('a'))")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select_from, ast.JoinExpr)
        assert isinstance(expr.select_from.table, ast.PivotExpr)
        assert isinstance(expr.select_from.type, ast.SelectQueryType)

        pivot = expr.select_from.table
        column_expr = pivot.columns[0].column
        if isinstance(column_expr, ast.Alias):
            column_expr = column_expr.expr
        assert isinstance(column_expr, ast.Field)
        assert isinstance(column_expr.type, ast.FieldType)

    def test_pivot_join_basic_resolves(self):
        expr = self._select("SELECT 1 FROM events JOIN events AS e2 ON 1 PIVOT (count() FOR events.event IN ('a'))")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select_from, ast.JoinExpr)
        assert isinstance(expr.select_from.table, ast.PivotExpr)
        pivot = expr.select_from.table
        assert isinstance(pivot.table, ast.JoinExpr)
        column_expr = pivot.columns[0].column
        if isinstance(column_expr, ast.Alias):
            column_expr = column_expr.expr
        assert isinstance(column_expr, ast.Field)
        assert isinstance(column_expr.type, ast.FieldType)

    def test_pivot_expression_column_resolves(self):
        expr = self._select("SELECT 1 FROM events PIVOT (count() FOR toYear(timestamp) IN (2015))")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select_from, ast.JoinExpr)
        assert isinstance(expr.select_from.table, ast.PivotExpr)

    def test_pivot_expression_unknown_column_error(self):
        with self.assertRaisesMessage(QueryError, 'PIVOT column "does_not_exist" was not found'):
            expr = self._select("SELECT 1 FROM events PIVOT (count() FOR toYear(does_not_exist) IN (2015))")
            resolve_types(expr, self.context, dialect="postgres")

    def test_pivot_aggregate_unknown_column_error(self):
        with self.assertRaisesMessage(QueryError, 'PIVOT column "thing" was not found'):
            expr = self._select("SELECT 1 FROM events PIVOT (sum(thing) FOR toYear(timestamp) IN (2015))")
            resolve_types(expr, self.context, dialect="postgres")

    def test_pivot_unknown_column_error(self):
        with self.assertRaisesMessage(QueryError, 'PIVOT column "does_not_exist" was not found'):
            expr = self._select("SELECT 1 FROM events PIVOT (count() FOR does_not_exist IN ('a'))")
            resolve_types(expr, self.context, dialect="postgres")

    def test_pivot_non_postgres_dialect_error(self):
        with self.assertRaisesMessage(QueryError, "PIVOT is not allowed in clickhouse dialect"):
            expr = self._select("SELECT 1 FROM events PIVOT (count() FOR event IN ('a'))")
            resolve_types(expr, self.context, dialect="clickhouse")

    def test_limit_with_ties_postgres_error(self):
        # WITH TIES is rejected by the Postgres printer's ``_assert_with_ties_supported`` hook
        # rather than by the resolver, so we need to run the full print pipeline to observe it.
        with self.assertRaisesMessage(QueryError, "WITH TIES is not supported in postgres dialect"):
            prepare_and_print_ast(
                self._select("SELECT 1 FROM events ORDER BY 1 LIMIT 1 WITH TIES"),
                self.context,
                "postgres",
            )

    def test_positional_refs_postgres(self):
        expr = self._select("SELECT #1, #2 FROM events")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select[0], ast.PositionalRef)
        assert isinstance(expr.select[1], ast.PositionalRef)

    def test_function_call_order_by_resolves(self):
        expr = self._select("SELECT sum(event ORDER BY timestamp DESC) FROM events")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select[0], ast.Call)
        call = expr.select[0]
        assert call.order_by is not None
        assert len(call.order_by) == 1
        assert call.order_by[0].order == "DESC"
        order_expr = call.order_by[0].expr
        if isinstance(order_expr, ast.Alias):
            order_expr = order_expr.expr
        assert isinstance(order_expr, ast.Field)
        assert isinstance(order_expr.type, ast.FieldType)

    def test_function_call_filter_resolves(self):
        expr = self._select("SELECT sum(event) FILTER (WHERE event = 'a') FROM events")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select[0], ast.Call)
        call = expr.select[0]
        assert call.filter_expr is not None
        assert isinstance(call.filter_expr, ast.CompareOperation)
        left = call.filter_expr.left
        if isinstance(left, ast.Alias):
            left = left.expr
        assert isinstance(left, ast.Field)
        assert isinstance(left.type, ast.FieldType)

    def test_unpivot_include_nulls_resolves(self):
        expr = self._select(
            "SELECT field_name, field_value FROM events UNPIVOT INCLUDE NULLS (field_value FOR field_name IN (event))"
        )
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select_from, ast.JoinExpr)
        assert isinstance(expr.select_from.table, ast.UnpivotExpr)
        assert expr.select_from.table.include_nulls is True

    def test_unpivot_join_basic_resolves(self):
        expr = self._select(
            "SELECT field_name, field_value FROM events JOIN events AS e2 ON 1 "
            "UNPIVOT (field_value FOR field_name IN (events.event))"
        )
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="postgres"))
        assert isinstance(expr.select_from, ast.JoinExpr)
        assert isinstance(expr.select_from.table, ast.UnpivotExpr)
        assert isinstance(expr.select_from.type, ast.SelectQueryType)

    def test_positional_refs_non_postgres_error(self):
        with self.assertRaisesMessage(QueryError, "Positional references are not allowed in clickhouse dialect"):
            expr = self._select("SELECT #1 FROM events")
            resolve_types(expr, self.context, dialect="clickhouse")

    def test_subquery_alias_columns_remap(self):
        # Subquery with alias column list: SELECT * FROM (SELECT 1, 'a') AS v(id, name)
        # The resolver should remap columns so that v.id and v.name resolve correctly,
        # and SELECT * expansion uses the aliased names, not the original ones.
        expr = self._select("SELECT * FROM (SELECT 1, 'a') AS v(id, name)")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert isinstance(expr.select_from, ast.JoinExpr)
        assert isinstance(expr.select_from.type, ast.SelectQueryAliasType)
        assert isinstance(expr.select_from.type.select_query_type, ast.SelectQueryType)
        columns = expr.select_from.type.select_query_type.columns
        assert "id" in columns, f"Expected 'id' in columns, got {list(columns.keys())}"
        assert "name" in columns, f"Expected 'name' in columns, got {list(columns.keys())}"

    def test_subquery_alias_columns_qualified_access(self):
        # Qualified access via alias column names should resolve
        expr = self._select("SELECT v.id, v.name FROM (SELECT 1, 'a') AS v(id, name)")
        expr = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        assert len(expr.select) == 2
        for col in expr.select:
            assert isinstance(col, ast.Alias)
            assert isinstance(col.expr, ast.Field)
            assert isinstance(col.expr.type, ast.FieldType)
        assert cast(ast.Alias, expr.select[0]).alias == "id"
        assert cast(ast.Alias, expr.select[1]).alias == "name"

    def test_subquery_alias_columns_count_mismatch(self):
        # Providing wrong number of alias columns for a subquery should error
        with self.assertRaises(QueryError):
            expr = self._select("SELECT * FROM (SELECT 1, 'a') AS v(id, name, extra)")
            resolve_types(expr, self.context, dialect="clickhouse")

    @parameterized.expand(
        [
            (
                "select_alias_shadows_properties",
                "SELECT argMin(properties, timestamp) as properties FROM events WHERE properties.foo = 'bar'",
            ),
            (
                "select_alias_shadows_deeper_chain",
                "SELECT argMin(properties, timestamp) as properties FROM events WHERE properties.a.b = 1",
            ),
        ]
    )
    def test_alias_shadowing_table_field_property_access(self, _name, query):
        expr = self._select(query)
        with self.assertRaisesRegex(QueryError, "Cannot access property.*renaming the alias"):
            resolve_types(expr, self.context, dialect="clickhouse")

    # A malformed string literal compared to a UUID column (events.uuid, person ids) would fail
    # the whole query at ClickHouse execution time with the opaque CANNOT_PARSE_UUID, so the
    # resolver must reject it with a message naming the value
    @parameterized.expand(
        [
            ("person_id_eq", "SELECT event FROM events WHERE person_id = '2026072018044213140'"),
            ("person_id_literal_on_left", "SELECT event FROM events WHERE '2026072018044213140' != person_id"),
            (
                "events_uuid_in_tuple",
                "SELECT event FROM events WHERE uuid IN ('0198a4c2-8b3d-7e50-b4a1-2f9c6d8e0a1b', 'nope')",
            ),
            ("person_subtable_id", "SELECT event FROM events WHERE person.id = 'not-a-uuid'"),
            ("persons_scope_id", "SELECT id FROM persons WHERE id = 'not-a-uuid'"),
        ]
    )
    def test_invalid_uuid_literal_comparison_raises(self, _name, query):
        expr = self._select(query)
        with self.assertRaisesRegex(QueryError, "can never match .*, which holds UUIDs"):
            resolve_types(expr, self.context, dialect="clickhouse")

    def test_invalid_uuid_literal_message_makes_whitespace_visible(self):
        # the value and the suggested example must not read as the same string on screen
        expr = self._select("SELECT event FROM events WHERE person_id = 'not a uuid '")
        with self.assertRaisesRegex(QueryError, r"'not a uuid '"):
            resolve_types(expr, self.context, dialect="clickhouse")

    @parameterized.expand(
        [
            # a truncated id is a near miss, so the digit count explains the mismatch
            ("truncated_uuid", "'0198a4c2-8b3d'", True),
            ("numeric_id", "'2026072018044213140'", True),
            # on text that was never a UUID attempt the same count would just read as noise
            ("arbitrary_text", "'not a uuid'", False),
        ]
    )
    def test_invalid_uuid_literal_message_counts_digits_only_for_near_misses(self, _name, literal, expects_count):
        expr = self._select(f"SELECT event FROM events WHERE person_id = {literal}")
        with self.assertRaises(QueryError) as raised:
            resolve_types(expr, self.context, dialect="clickhouse")
        assert ("hexadecimal digits" in str(raised.exception)) is expects_count

    # ClickHouse only parses the canonical dashed-hex form, but these all name the same UUID —
    # normalize them instead of dead-ending a user who pasted one
    @parameterized.expand(
        [
            ("trailing_newline", "'0198a4c2-8b3d-7e50-b4a1-2f9c6d8e0a1b\n'"),
            ("surrounding_whitespace", "'  0198a4c2-8b3d-7e50-b4a1-2f9c6d8e0a1b '"),
            ("uppercase", "'0198A4C2-8B3D-7E50-B4A1-2F9C6D8E0A1B'"),
            ("no_dashes", "'0198a4c28b3d7e50b4a12f9c6d8e0a1b'"),
            ("braces", "'{0198a4c2-8b3d-7e50-b4a1-2f9c6d8e0a1b}'"),
            ("urn_prefix", "'urn:uuid:0198a4c2-8b3d-7e50-b4a1-2f9c6d8e0a1b'"),
        ]
    )
    def test_non_canonical_uuid_literal_is_canonicalized(self, _name, literal):
        expr = self._select(f"SELECT event FROM events WHERE person_id = {literal}")
        resolved = cast(ast.SelectQuery, resolve_types(expr, self.context, dialect="clickhouse"))
        where = cast(ast.CompareOperation, resolved.where)
        assert cast(ast.Constant, where.right).value == "0198a4c2-8b3d-7e50-b4a1-2f9c6d8e0a1b"

    @parameterized.expand(
        [
            ("valid_uuid", "SELECT event FROM events WHERE person_id = '0198a4c2-8b3d-7e50-b4a1-2f9c6d8e0a1b'"),
            ("string_column_untouched", "SELECT event FROM events WHERE distinct_id = 'not-a-uuid'"),
            ("subquery_untouched", "SELECT event FROM events WHERE person_id IN (SELECT person_id FROM events)"),
        ]
    )
    def test_uuid_literal_comparison_allows(self, _name, query):
        expr = self._select(query)
        resolve_types(expr, self.context, dialect="clickhouse")

    def test_uuid_literal_guard_skipped_for_non_clickhouse_dialects(self):
        # other target dialects accept UUID text forms ClickHouse doesn't (braces, no dashes),
        # so the canonical-form guard must not reject their queries
        expr = self._select("SELECT event FROM events WHERE person_id = 'not-a-uuid'")
        resolve_types(expr, self.context, dialect="postgres")

    @parameterized.expand(
        [
            (
                "datetime_not_eq_empty",
                "SELECT event FROM events WHERE timestamp != ''",
                "'timestamp', which holds dates and times",
            ),
            (
                "date_column_not_eq_empty",
                "SELECT rate FROM exchange_rate WHERE date != ''",
                "'date', which holds dates",
            ),
            (
                "blank_literal_on_left_ordering",
                "SELECT event FROM events WHERE ' ' < timestamp",
                "'timestamp', which holds dates and times",
            ),
            (
                "in_tuple",
                "SELECT rate FROM exchange_rate WHERE date IN ('2026-01-31', '')",
                "'date', which holds dates",
            ),
        ]
    )
    def test_blank_date_literal_raises(self, _name, query, subject):
        expr = self._select(query)
        with self.assertRaisesRegex(QueryError, f"can never match {subject}\\."):
            resolve_types(expr, self.context, dialect="clickhouse")

    def test_blank_date_literal_hint_quotes_the_column(self):
        expr = self._select("SELECT date AS `Ordered At` FROM exchange_rate WHERE `Ordered At` = ''")
        with self.assertRaisesRegex(QueryError, "use `Ordered At` IS NOT NULL\\."):
            resolve_types(expr, self.context, dialect="clickhouse")

    @parameterized.expand(
        [
            ("loose_date_form", "SELECT rate FROM exchange_rate WHERE date = '2026-1-5'", "clickhouse"),
            ("datetime_month_name", "SELECT event FROM events WHERE timestamp < 'December'", "clickhouse"),
            ("string_column_untouched", "SELECT event FROM events WHERE distinct_id != ''", "clickhouse"),
            ("non_clickhouse_dialect", "SELECT event FROM events WHERE timestamp != ''", "postgres"),
            (
                # Direct queries resolve as HogQL, then run on their own database.
                "hogql_dialect_cte",
                "WITH q AS (SELECT timestamp FROM events) SELECT timestamp FROM q WHERE timestamp != ''",
                "hogql",
            ),
        ]
    )
    def test_date_literal_comparison_allows(self, _name, query, dialect):
        expr = self._select(query)
        resolve_types(expr, self.context, dialect=dialect)

    @parameterized.expand(
        [
            ("direct", "SELECT properties.$browser, count() FROM events GROUP BY timestamp, properties", None),
            ("ordinal", "SELECT properties, count() FROM events GROUP BY 1", None),
            ("alias", "SELECT properties AS p, count() FROM events GROUP BY p", None),
            ("group_by_all", "SELECT properties, count() FROM events GROUP BY ALL", None),
            ("grouping_sets", "SELECT event, count() FROM events GROUP BY GROUPING SETS ((event), (properties))", None),
            ("tuple_key", "SELECT properties.$browser, count() FROM events GROUP BY (properties, event)", None),
            ("group_by_all_inside_an_expression", "SELECT tuple(properties, count()) FROM events GROUP BY ALL", None),
            ("tuple_alias", "SELECT tuple(properties, event) AS k, count() FROM events GROUP BY k", None),
            ("tuple_under_group_by_all", "SELECT tuple(properties, event), count() FROM events GROUP BY ALL", None),
            (
                "aggregate_alias_under_group_by_all",
                "SELECT count() AS n, if(n > 0, properties, '') AS p FROM events GROUP BY ALL",
                None,
            ),
            (
                "nested_aggregate_alias_under_group_by_all",
                "SELECT (count() AS n) + 1, if(n > 0, properties, '') FROM events GROUP BY ALL",
                None,
            ),
            (
                "document_behind_doubled_aliases_under_group_by_all",
                _doubled_alias_chain("properties", 40, "ALL"),
                None,
            ),
            (
                "nested_tuple_alias",
                "SELECT toString(tuple(properties, event) AS k), count() FROM events GROUP BY k",
                None,
            ),
            ("aliased_ordinal", "SELECT properties, properties.browser, count() FROM events GROUP BY (1 AS k)", None),
            (
                "alias_shadowing_a_column",
                "SELECT properties AS event, properties.x, any(events.event) FROM events GROUP BY event",
                None,
            ),
            (
                "subquery_column",
                "SELECT properties, count() FROM (SELECT properties FROM events) GROUP BY properties",
                None,
            ),
            (
                "cte_alias_column",
                "WITH e AS (SELECT properties AS p FROM events) SELECT p, count() FROM e GROUP BY p",
                None,
            ),
            (
                "nested_union_column",
                "SELECT properties, count() FROM ((SELECT properties FROM events UNION ALL SELECT properties FROM events) UNION ALL SELECT properties FROM events) GROUP BY properties",
                None,
            ),
            ("column_aliased_table", "SELECT p.$browser, count() FROM events AS e(uuid, event, p) GROUP BY p", None),
            (
                "person_properties_on_events",
                "SELECT count() FROM events GROUP BY person.properties",
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
            ),
        ]
    )
    def test_whole_properties_document_cannot_be_a_grouping_key(
        self, _name: str, query: str, poe_mode: PersonsOnEventsMode | None
    ) -> None:
        context = self.context
        if poe_mode is not None:
            modifiers = create_default_modifiers_for_team(self.team, HogQLQueryModifiers(personsOnEventsMode=poe_mode))
            database = Database.create_for(team=self.team, modifiers=modifiers)
            context = HogQLContext(
                database=database, team_id=self.team.pk, enable_select_queries=True, modifiers=modifiers
            )
        with self.assertRaisesMessage(QueryError, "Can't group by the whole properties column"):
            resolve_types(self._select(query), context, dialect="clickhouse")

    @parameterized.expand(
        [
            ("property_key", "SELECT properties.$browser, count() FROM events GROUP BY properties.$browser"),
            (
                "json_function",
                "SELECT JSONExtractString(properties, '$browser'), count() FROM events GROUP BY JSONExtractString(properties, '$browser')",
            ),
            ("to_string", "SELECT toString(properties), count() FROM events GROUP BY toString(properties)"),
            ("ordinal_to_key", "SELECT event, count() FROM events GROUP BY 1"),
            ("aggregate_under_group_by_all", "SELECT any(properties), count() FROM events GROUP BY ALL"),
            ("aggregate_argument", "SELECT any(properties) FROM events GROUP BY event"),
            (
                "aggregate_alias_wrapping_the_document",
                "SELECT count() AS n, if(n > 0, toString(properties), '') FROM events GROUP BY ALL",
            ),
            ("subquery_wrapped", "SELECT s, count() FROM (SELECT toString(properties) AS s FROM events) GROUP BY s"),
            ("tuple_of_keys", "SELECT properties.$browser, count() FROM events GROUP BY (properties.$browser, event)"),
            ("persons_document", "SELECT properties.email, count() FROM persons GROUP BY properties"),
            (
                "column_aliased_properties",
                "SELECT event AS properties, any(events.properties) FROM events GROUP BY properties",
            ),
            ("lambda_argument_named_like_an_alias", "SELECT arrayMap(x -> x, [1]) AS x FROM events GROUP BY ALL"),
            (
                "lambda_local_alias",
                "SELECT event AS p, any(arrayMap(x -> (properties AS p), [1])) FROM events GROUP BY p",
            ),
            ("aggregate_behind_doubled_aliases_under_group_by_all", _doubled_alias_chain("count()", 40, "ALL")),
            ("doubled_aliases_as_the_grouping_key", _doubled_alias_chain("event", 40, "e40")),
        ]
    )
    def test_grouping_by_a_property_key_or_a_wrapped_document_resolves(self, _name: str, query: str) -> None:
        resolve_types(self._select(query), self.context, dialect="clickhouse")
