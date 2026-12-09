import re
import sqlite3
import datetime
from contextlib import closing

import pytest
from unittest import mock

import duckdb
from syrupy.assertion import SnapshotAssertion

from posthog.schema import CustomBotCondition, CustomBotField, CustomBotMatcher, CustomBotRule, HogQLQueryModifiers

from posthog.hogql import ast
from posthog.hogql.constants import HogQLDialect, HogQLQuerySettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.direct_trino_table import DirectTrinoTable
from posthog.hogql.database.models import (
    BooleanDatabaseField,
    DateTimeDatabaseField,
    DecimalDatabaseField,
    ExpressionField,
    IntegerDatabaseField,
    SavedQuery,
    StringArrayDatabaseField,
    StringDatabaseField,
    StringJSONDatabaseField,
    TableNode,
    UUIDDatabaseField,
)
from posthog.hogql.database.s3_table import DataWarehouseTable
from posthog.hogql.database.trino_locator import TrinoModelLocatorKey
from posthog.hogql.errors import QueryError
from posthog.hogql.escape_sql import escape_trino_identifier, escape_trino_string
from posthog.hogql.functions.mapping import (
    FUNCTION_ALIASES,
    HOGQL_AGGREGATIONS,
    HOGQL_CLICKHOUSE_FUNCTIONS,
    HOGQL_POSTHOG_FUNCTIONS,
)
from posthog.hogql.helpers.timestamp_visitor import is_time_or_interval_constant
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.printer import prepare_and_print_ast, prepare_ast_for_printing, print_prepared_ast
from posthog.hogql.printer.trino_functions import (
    TRINO_AGGREGATE_COMBINATORS,
    TRINO_FUNCTION_HANDLERS_LOWER,
    TRINO_FUNCTION_RENAMES_LOWER,
    TRINO_PASSTHROUGH_FUNCTIONS,
)
from posthog.hogql.resolver import resolve_types
from posthog.hogql.transforms.trino.errors import TrinoLoweringError
from posthog.hogql.transforms.trino.transpiler import TrinoTranspilerInput, transpile_prepared_hogql_to_trino
from posthog.hogql.transforms.trino.validate import _SPECIAL_CALLS
from posthog.hogql.trino_parameters import convert_pyformat_placeholders

from posthog.schema_enums import FilterLogicalOperator, PersonsOnEventsMode


def _trino_modifiers() -> HogQLQueryModifiers:
    # A pinned events schema keeps printing off the instance setting, which these tests have no database to read.
    return HogQLQueryModifiers(
        personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
        useNewEventsSchema=False,
    )


def _group_array(values: str) -> str:
    return f"coalesce(filter({values}, __hogql_group_array_value -> __hogql_group_array_value IS NOT NULL), ARRAY[])"


def _context_with_trino_table() -> HogQLContext:
    database = Database(include_posthog_tables=False)
    database.tables.add_child(
        TableNode(
            name="users",
            table=DirectTrinoTable(
                name="users",
                fields={
                    "id": IntegerDatabaseField(name="id", nullable=False),
                    "user_id": StringDatabaseField(name="user_id", nullable=False),
                    "uuid": UUIDDatabaseField(name="uuid", nullable=False),
                    "created_at": DateTimeDatabaseField(name="created_at", nullable=False),
                    "properties": StringJSONDatabaseField(name="properties", nullable=False),
                },
                external_data_source_id="source-id",
                trino_catalog="ducklake",
                trino_schema="analytics",
                trino_table_name="users",
                has_complete_columns=True,
            ),
        )
    )
    return HogQLContext(
        database=database,
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        limit_top_select=False,
        restricted_properties=set(),
    )


@pytest.mark.parametrize("expose_physical_names", [True, False])
def test_star_projection_preserves_logical_name_for_physical_column_alias(expose_physical_names: bool) -> None:
    database = Database(include_posthog_tables=False)
    database.tables.add_child(
        TableNode(
            name="subscriptions",
            table=DirectTrinoTable(
                name="subscriptions",
                fields={
                    **({"customer": StringDatabaseField(name="customer")} if expose_physical_names else {}),
                    "customer_id": StringDatabaseField(name="customer"),
                    "__created": IntegerDatabaseField(name="created", hidden=True),
                    **({"created": IntegerDatabaseField(name="created")} if expose_physical_names else {}),
                    "created_at": ExpressionField(
                        name="created_at", expr=parse_expr("toDateTime(__created)"), isolate_scope=True
                    ),
                },
                external_data_source_id="source-id",
                trino_catalog="ducklake",
                trino_schema="billing",
                trino_table_name="subscriptions",
                has_complete_columns=True,
            ),
        )
    )
    context = HogQLContext(
        database=database,
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        limit_top_select=False,
        restricted_properties=set(),
    )

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT customer_id FROM (SELECT * FROM subscriptions)"),
        context,
        "trino",
    )

    assert sql.startswith('SELECT "customer_id" FROM (SELECT "subscriptions"."customer"')
    assert '"subscriptions"."customer" AS "customer_id"' in sql
    assert 'AS "created_at" FROM "ducklake"."billing"."subscriptions"' in sql

    window_sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT customer_id AS customer_id, "
            "row_number() OVER (PARTITION BY customer_id ORDER BY customer_id) AS row_number FROM subscriptions"
        ),
        context,
        "trino",
    )
    assert 'PARTITION BY "subscriptions"."customer" ORDER BY "subscriptions"."customer" ASC' in window_sql

    where_sql, _ = prepare_and_print_ast(
        parse_select("SELECT customer_id AS c FROM subscriptions WHERE c != ''"),
        context,
        "trino",
    )
    assert 'WHERE ("subscriptions"."customer" != ' in where_sql

    order_sql, _ = prepare_and_print_ast(
        parse_select("SELECT customer_id AS c, 0 AS s FROM subscriptions AS s ORDER BY c"),
        context,
        "trino",
    )
    assert order_sql.endswith("ORDER BY 1 ASC")

    join_sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT s.customer_id, other.created_at FROM subscriptions AS s "
            "LEFT ANY JOIN subscriptions AS other ON s.customer_id = other.customer_id"
        ),
        context,
        "trino",
    )
    assert '"__hogql_any_source_0"."customer"' in join_sql


def test_prints_resolved_query_with_explicit_trino_locator_and_bound_value() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT user_id, toDate(created_at) FROM users WHERE user_id = 'person-1'"),
        context,
        "trino",
    )

    assert sql == (
        'SELECT "users"."user_id", CAST("users"."created_at" AS DATE) '
        'FROM "ducklake"."analytics"."users" AS "users" WHERE ("users"."user_id" = \'person-1\')'
    )
    assert context.values == {}


def test_prints_expanded_saved_query_after_detaching_from_database() -> None:
    context = _context_with_trino_table()
    assert context.database is not None
    context.database.tables.add_child(
        TableNode(
            name="accounts",
            table=SavedQuery(
                id="accounts",
                name="accounts",
                query="SELECT user_id AS account_id FROM users",
                fields={"account_id": StringDatabaseField(name="account_id")},
            ),
        )
    )

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT account_id FROM accounts"),
        context,
        "trino",
    )

    assert sql == (
        'SELECT "accounts"."account_id" FROM '
        '(SELECT "users"."user_id" AS "account_id" FROM "ducklake"."analytics"."users" AS "users") AS "accounts"'
    )


@pytest.mark.parametrize(
    "query",
    [
        "SELECT user_id FROM users WHERE user_id = 'person-1'",
        "SELECT properties.color, count() FROM users GROUP BY properties.color",
        "SELECT user_id FROM users ORDER BY created_at DESC LIMIT 2 BY user_id",
        "WITH seed AS (SELECT 7 AS n) SELECT n FROM seed UNION ALL SELECT n FROM seed",
        "SELECT user_id FROM users WHERE user_id IN ['violet', 'amber']",
    ],
)
def test_prepared_trino_transpiler_does_not_rebuild_the_schema_database(
    query: str, snapshot: SnapshotAssertion
) -> None:
    preparation_context = _context_with_trino_table()
    prepared = prepare_ast_for_printing(parse_select(query), preparation_context, "trino")
    assert prepared is not None
    assert preparation_context.database is not None

    transpiler_input = TrinoTranspilerInput(
        node=prepared,
        values=tuple(preparation_context.values.items()),
        table_locators=preparation_context.trino_table_locators,
        persons_on_events_mode=preparation_context.modifiers.personsOnEventsMode,
        convert_to_project_timezone=preparation_context.modifiers.convertToProjectTimezone,
        limit_top_select=preparation_context.limit_top_select,
        limit_context=preparation_context.limit_context,
        timezone=preparation_context.database.get_timezone(),
        week_start_day=preparation_context.database.get_week_start_day(),
    )

    with mock.patch(
        "posthog.hogql.database.database.Database.create_for",
        side_effect=AssertionError("the prepared transpiler must not build a database"),
    ):
        transpiled = transpile_prepared_hogql_to_trino(transpiler_input)

    assert (transpiled.sql, transpiled.values) == snapshot


@pytest.mark.parametrize(
    "week_start_day, expected",
    [
        (0, "date_add('day', -1, date_trunc('week', date_add('day', 1, "),
        (1, "CAST(date_trunc('week', "),
    ],
)
def test_to_start_of_week_accepts_the_week_start_day_stored_on_the_team(week_start_day: int, expected: str) -> None:
    context = _context_with_trino_table()
    assert context.database is not None
    users = context.database.tables.children["users"]
    # The team row stores the week start day as a plain integer, not as the enum.
    context.database = Database(week_start_day=week_start_day, include_posthog_tables=False)  # type: ignore[arg-type]
    context.database.tables.add_child(users)

    sql, _ = prepare_and_print_ast(parse_select("SELECT toStartOfWeek(created_at) FROM users"), context, "trino")

    assert expected in sql


def test_prints_trino_lambda_syntax() -> None:
    context = HogQLContext()
    node = ast.Lambda(args=["value"], expr=ast.Field(chain=["value"], type=ast.LambdaArgumentType(name="value")))

    assert print_prepared_ast(node, context, "trino") == '"value" -> "value"'


def test_uses_trino_arbitrary_value_aggregate_for_any_variants() -> None:
    context = HogQLContext()

    assert print_prepared_ast(ast.Call(name="any", args=[ast.Constant(value=1)]), context, "trino") == "arbitrary(1)"
    assert (
        print_prepared_ast(ast.Call(name="anyLast", args=[ast.Constant(value=1)]), context, "trino") == "arbitrary(1)"
    )


@pytest.mark.parametrize(
    ("query", "feature_code"),
    [
        ("SELECT event FROM events", "TRINO_TABLE_LOCATOR_MISSING"),
        ("SELECT id FROM persons", "TRINO_TABLE_LOCATOR_MISSING"),
        ("SELECT id FROM orders", "TRINO_TABLE_LOCATOR_MISSING"),
        ("SELECT id FROM system.support_tickets", "TRINO_APP_DATABASE_TABLE_UNSUPPORTED"),
        ("SELECT distinct_id FROM person_distinct_ids", "TRINO_CLICKHOUSE_ONLY_TABLE_UNSUPPORTED"),
    ],
)
def test_rejects_table_without_trino_locator(query: str, feature_code: str) -> None:
    database = Database(include_posthog_tables=True)
    database.tables.add_child(
        TableNode(
            name="orders",
            table=DataWarehouseTable(
                name="orders",
                url="http://example.com/orders",
                format="Parquet",
                fields={"id": StringDatabaseField(name="id")},
            ),
        )
    )
    context = HogQLContext(
        database=database,
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        limit_top_select=False,
        restricted_properties=set(),
        use_new_events_schema=False,
        apply_events_retention_floor=False,
    )

    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(parse_select(query), context, "trino")

    assert error.value.feature_code == feature_code


def test_renamed_model_reads_its_own_table_when_another_model_now_owns_its_backing_name() -> None:
    database = Database(include_posthog_tables=False)
    database.tables.add_child(
        TableNode(
            name="bar",
            table=DataWarehouseTable(
                name="foo",
                url="http://example.com/models/a",
                format="Parquet",
                structure="`id` String",
                fields={"id": StringDatabaseField(name="id")},
                saved_query_id="renamed-model",
            ),
        )
    )
    context = HogQLContext(
        database=database,
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        limit_top_select=False,
        restricted_properties=set(),
        trino_table_locators={
            "foo": ("ducklake", "models", "model_now_named_foo"),
            TrinoModelLocatorKey(saved_query_id="renamed-model"): ("ducklake", "models", "model_renamed_to_bar"),
        },
    )

    sql, _ = prepare_and_print_ast(parse_select("SELECT id FROM bar"), context, "trino")

    assert 'FROM "ducklake"."models"."model_renamed_to_bar"' in sql


def test_normalizes_prewhere_before_validation() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT user_id FROM users PREWHERE user_id != 'blocked' WHERE user_id != 'deleted'"),
        context,
        "trino",
    )

    assert "PREWHERE" not in sql
    assert sql.count('"users"."user_id" !=') == 2


def test_lowers_distinct_limit_by_after_distinct_projection() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT DISTINCT user_id FROM users ORDER BY user_id LIMIT 1 BY user_id"),
        _context_with_trino_table(),
        "trino",
    )

    assert 'SELECT DISTINCT "users"."user_id" AS "user_id"' in sql
    assert 'row_number() OVER (PARTITION BY "__hogql_trino_distinct_0"."user_id"' in sql
    assert 'WHERE ("__hogql_trino_source_1"."__hogql_limit_by_row_1" <= 1)' in sql


def test_ignores_clickhouse_cte_materialization_hint() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("WITH chosen AS MATERIALIZED (SELECT user_id FROM users) SELECT user_id FROM chosen"),
        _context_with_trino_table(),
        "trino",
    )

    assert 'WITH "chosen" AS (SELECT "users"."user_id" FROM "ducklake"."analytics"."users" AS "users")' in sql
    assert "MATERIALIZED" not in sql


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        (
            "intDiv(toInt(user_id), 1000)",
            '(CAST(TRY_CAST("users"."user_id" AS BIGINT) AS BIGINT) / CAST(1000 AS BIGINT))',
        ),
        ("arrayZip([1, 2], [3, 4])", "zip(ARRAY[1, 2], ARRAY[3, 4])"),
        (
            "arrayZip(groupArray(user_id), groupArray(created_at))",
            "IF(cardinality(" + _group_array('array_agg("users"."user_id")') + ") = "
            "cardinality(" + _group_array('array_agg("users"."created_at")') + "), zip(",
        ),
        ("extractURLParameter(user_id, 'ref')", "coalesce(substr(element_at(filter(split(IF(strpos("),
        ("extractAllGroups(user_id, '([a-z]+)')", "__hogql_index -> ARRAY[coalesce(element_at("),
        (
            "extractAllGroups(user_id, '([a-z]+)=([0-9]+)')",
            "__hogql_index -> ARRAY[coalesce(element_at(",
        ),
        (
            "replaceRegexpOne(user_id, '([a-z]+)', 'x')",
            "__hogql_match -> __hogql_match[1] || 'x' || __hogql_match[4]",
        ),
        (
            "roundBankers(sum(length(user_id)), -1)",
            'transform(ARRAY[sum(length("users"."user_id"))], __hogql_round_value ->',
        ),
        ("median(length(user_id))", 'approx_percentile(length("users"."user_id"), 0.5)'),
        (
            "medianIf(length(user_id), length(user_id) > 1)",
            'approx_percentile(length("users"."user_id"), 0.5) FILTER (WHERE',
        ),
        ("arrayMap(value -> value + 1, [1, 2])", 'transform(ARRAY[1, 2], "value" -> ("value" + 1))'),
        (
            "arrayMap((left, right) -> left + right, [1, 2], [3, 4])",
            'zip_with(ARRAY[1, 2], ARRAY[3, 4], ("left", "right") -> ("left" + "right"))',
        ),
        ("arrayFilter(value -> value > 1, [1, 2])", 'filter(ARRAY[1, 2], "value" -> ("value" > 1))'),
        ("arrayFold((state, value) -> state + value, [1, 2], 0)", "reduce(ARRAY[1, 2], 0,"),
        ("arrayReverseSort(value -> value, [1, 2])", "reverse(transform(array_sort("),
        (
            "arrayElement([1, 2], 1)",
            "element_at(transform(ARRAY[ROW(ARRAY[1, 2], 1)], __hogql_array_read -> "
            "IF(__hogql_array_read[1] IS NOT NULL AND (__hogql_array_read[2] > cardinality(__hogql_array_read[1]) "
            "OR __hogql_array_read[2] < -cardinality(__hogql_array_read[1])), TINYINT '0', "
            "element_at(__hogql_array_read[1], __hogql_array_read[2]))), 1)",
        ),
        (
            "arrayElement([1, 2], length(user_id) - 1)",
            'ROW(ARRAY[1, 2], (length("users"."user_id") - 1))], __hogql_array_read -> '
            "IF(__hogql_array_read[1] IS NOT NULL AND (__hogql_array_read[2] = 0 OR ",
        ),
        (
            "[1, 2][-1]",
            "ROW(ARRAY[1, 2], -1)], __hogql_array_read -> IF(__hogql_array_read[1] IS NOT NULL AND (__hogql_array_read[2] > ",
        ),
        (
            "arrayElement([1, 2], 0)",
            "ROW(ARRAY[1, 2], 0)], __hogql_array_read -> IF(__hogql_array_read[1] IS NOT NULL AND (__hogql_array_read[2] > ",
        ),
        ("['a'][3]", "cardinality(__hogql_array_read[1])), '', element_at("),
        ("[1.5, 2.5][3]", "cardinality(__hogql_array_read[1])), REAL '0', element_at("),
        ("[assumeNotNull(toDecimal(id, 2))][3]", "cardinality(__hogql_array_read[1])), DECIMAL '0', element_at("),
        ("[empty(user_id)][3]", "cardinality(__hogql_array_read[1])), FALSE, element_at("),
        ("[created_at][3]", 'SELECT element_at(ARRAY["users"."created_at"], 3)'),
        ("[[1]][3]", "cardinality(__hogql_array_read[1])), ARRAY[], element_at("),
        ("[1, NULL][3]", "element_at(ARRAY[1, NULL], 3)"),
        ("[properties][3]", 'element_at(ARRAY["users"."properties"], 3)'),
        ("[uuid][3]", 'element_at(ARRAY["users"."uuid"], 3)'),
        ("[now() - created_at][3]", 'element_at(ARRAY[(now() - "users"."created_at")], 3)'),
        ("groupArray(empty(user_id))[1]", "cardinality(__hogql_array_read[1])), FALSE, element_at("),
        ("[toDate(created_at)][3]", "cardinality(__hogql_array_read[1])), DATE '1970-01-01', element_at("),
        ("[length(user_id) + 1][3]", "cardinality(__hogql_array_read[1])), TINYINT '0', element_at("),
        (
            "map('a', 1)['b']",
            "SELECT element_at(transform(ARRAY[ROW(map(ARRAY['a'], ARRAY[1]), 'b')], __hogql_map_read -> "
            "IF(contains(map_keys(__hogql_map_read[1]), __hogql_map_read[2]), "
            "element_at(__hogql_map_read[1], __hogql_map_read[2]), "
            "IF(__hogql_map_read[1] IS NULL OR __hogql_map_read[2] IS NULL, NULL, TINYINT '0'))), 1)",
        ),
        ("map('a', user_id)['b']", "IF(__hogql_map_read[1] IS NULL OR __hogql_map_read[2] IS NULL, NULL, ''))"),
        ("map('a', [1])[user_id]", "IF(__hogql_map_read[1] IS NULL OR __hogql_map_read[2] IS NULL, NULL, ARRAY[]))"),
        (
            "map('a', empty(user_id))['b']",
            "IF(__hogql_map_read[1] IS NULL OR __hogql_map_read[2] IS NULL, NULL, FALSE))",
        ),
        ("map('a', toNullable(1))['b']", "SELECT element_at(map(ARRAY['a'], ARRAY[1]), 'b')"),
        ("map('a', created_at)['b']", "SELECT element_at(map(ARRAY['a'], ARRAY[\"users\".\"created_at\"]), 'b')"),
        ("map('a', now() - created_at)['b']", "SELECT element_at(map(ARRAY['a'], ARRAY[(now() - "),
        (
            "mapFromArrays(['a'], [1])['b']",
            "IF(__hogql_map_read[1] IS NULL OR __hogql_map_read[2] IS NULL, NULL, TINYINT '0'))",
        ),
        (
            "mapFromArrays(['a'], groupArray(id))['b']",
            "IF(__hogql_map_read[1] IS NULL OR __hogql_map_read[2] IS NULL, NULL, TINYINT '0'))",
        ),
        ("mapFromArrays(['a'], [toNullable(1)])['b']", "SELECT element_at(map("),
        (
            "mapFromArrays(['a'], [empty(user_id)])['b']",
            "IF(__hogql_map_read[1] IS NULL OR __hogql_map_read[2] IS NULL, NULL, FALSE))",
        ),
        ("[today() - toDate(created_at)][1]", "SELECT element_at(ARRAY[(CURRENT_DATE - "),
        ("[if(id > 0, now() - created_at, now() - created_at)][1]", "SELECT element_at(ARRAY[CASE WHEN"),
        ("[greatest(now() - created_at, now() - created_at)][1]", "SELECT element_at(ARRAY[greatest("),
        (
            "groupArray(greatest(now() - created_at, now() - created_at))[1]",
            "SELECT element_at(coalesce(filter(array_agg(greatest(",
        ),
        ("[assumeNotNull(empty(user_id))][1]", 'SELECT element_at(ARRAY[("users"."user_id" IS NULL'),
        ("[assumeNotNull(isValidJSON(user_id))][1]", "SELECT element_at(ARRAY[(TRY(json_parse("),
        ("[greatest(empty(user_id), empty(user_id))][1]", "SELECT element_at(ARRAY[greatest("),
        ("[arrayMin([empty(user_id)])][1]", "SELECT element_at(ARRAY[array_min("),
        ("arrayMap(s -> empty(s), [user_id])[1]", 'SELECT element_at(transform(ARRAY["users"."user_id"], "s" ->'),
        ("indexOf([1, 2], 2)", "array_position(ARRAY[1, 2], 2)"),
        ("leftPad(user_id, 4, '0')", 'lpad("users"."user_id", 4,'),
        ("right(user_id, 2)", 'substr("users"."user_id", -(2))'),
        ("upperUTF8(user_id)", 'upper("users"."user_id")'),
        ("fromUnixTimestamp64Milli(1000)", "from_unixtime((CAST(1000 AS DOUBLE) / 1000e0))"),
        ("TRUNC(1.234, 2)", "(truncate(DOUBLE '1.234' * power(10, 2)) / power(10, 2))"),
        ("TRUNC(toDecimal(1.234, 3), 2)", "SELECT truncate(element_at(transform(ARRAY[DOUBLE '1.234']"),
        ("hasAny([1, 2], [2, 3])", "(cardinality(array_intersect(ARRAY[1, 2], ARRAY[2, 3])) > 0)"),
        (
            "range(2, 5)",
            "filter(element_at(transform(ARRAY[ROW(CAST(2 AS BIGINT), CAST(greatest((5) - 1, 2) AS BIGINT))]",
        ),
        ("tuple(1, 2).1", "(ROW(1, 2))[1]"),
        ("extract(user_id, 'id-(.*)')", 'regexp_extract("users"."user_id", \'id-(.*)\', 1)'),
        ("JSON_VALUE(user_id, '$.key')", 'json_value("users"."user_id", \'lax $.key\')'),
        (
            "quantileIf(0.9)(length(user_id), user_id != '')",
            'approx_percentile(length("users"."user_id"), DOUBLE \'0.9\') FILTER',
        ),
        ("argMax(user_id, created_at)", 'max_by("users"."user_id", "users"."created_at")'),
        ("toIntervalMonth(3)", "(CAST(3 AS BIGINT) * INTERVAL '1' MONTH)"),
        ("toInt(toDate('2022-01-01'))", "date_diff('day', DATE '1970-01-01', CAST("),
        ("toInt(created_at)", 'CAST(to_unixtime("users"."created_at") AS BIGINT)'),
        ("arrayCount(x -> x > 1, [1, 2, 3])", 'cardinality(filter(ARRAY[1, 2, 3], "x" -> ("x" > 1)))'),
        (
            "countEqual([1, 2, 1], 1)",
            "element_at(transform(ARRAY[ROW(ARRAY[1, 2, 1], 1)], __hogql_args -> cardinality(filter(",
        ),
        (
            "countEqual(groupArray(user_id), any(user_id))",
            "ARRAY[ROW(" + _group_array('array_agg("users"."user_id")') + ', arbitrary("users"."user_id"))]',
        ),
        ("coalesce(properties.enabled, false) = 0", "CAST(coalesce(CAST(json_extract_scalar("),
        ("countDistinctIf(user_id, user_id != '')", 'count(DISTINCT "users"."user_id") FILTER (WHERE'),
        ("multiSearchAnyCaseInsensitive(user_id, ['a']) = 1", "CAST(any_match("),
        ("toFloat64OrNull(user_id)", 'TRY_CAST("users"."user_id" AS DOUBLE)'),
        ("accurateCastOrNull(user_id, 'Int64')", "TRY_CAST(__hogql_accurate_cast_value AS DECIMAL(38, 18))"),
        ("DATE(created_at)", 'CAST("users"."created_at" AS DATE)'),
        ("domain(user_id)", "coalesce(TRY(url_extract_host(CAST("),
        ("multiplyDecimal(1, 2)", "CAST((1 * 2) AS DECIMAL(38, 0))"),
        ("quantileExact(0.9)(length(user_id))", "filter(coalesce(array_agg(length("),
        ("quantileExact(0.5)(log10(1 + length(user_id)))", "filter(coalesce(array_agg(log10("),
        ("ngramDistance(user_id, 'abc')", "MAP(VARBINARY, BIGINT)"),
        ("formatReadableTimeDelta(3661)", "'hour', 'hours'"),
        (
            "multiSearchAnyCaseInsensitive(user_id, ['Ab'])",
            "any_match(ARRAY['Ab'], __hogql_needle -> strpos(lower(",
        ),
        (
            "replaceOne(user_id, 'a', 'b')",
            "CASE WHEN length('a') = 0 OR strpos(\"users\".\"user_id\", 'a') = 0",
        ),
        ("floor(1.234, 2)", "(floor(DOUBLE '1.234' * power(10, 2)) / power(10, 2))"),
        ("ceil(-1.234, 2)", "(ceil(DOUBLE '-1.234' * power(10, 2)) / power(10, 2))"),
        ("md5(user_id AS TEXT)", 'to_hex(md5(to_utf8(CAST("users"."user_id" AS VARCHAR))))'),
        ("splitByString(',', user_id, 2)", 'ELSE slice(split("users"."user_id", \',\'), 1, 2) END'),
        ("splitByString('', user_id)", 'regexp_extract_all("users"."user_id", \'(?s).\')'),
        ("arraySlice([1, 2, 3], -2, -1)", "element_at(transform(ARRAY[ROW(ARRAY[1, 2, 3], -2, -1)]"),
        ("arraySort(x -> -x, [1, 3, 2])", 'transform(array_sort(transform(ARRAY[1, 3, 2], "x" -> ROW('),
        ("toStartOfInterval(created_at, INTERVAL 10 MINUTE)", " / 600e0) AS BIGINT) * 600"),
        ("toStartOfInterval(created_at, INTERVAL 2 MONTH)", "date_diff('month', TIMESTAMP '1900-01-01"),
        (
            "toStartOfInterval(created_at, INTERVAL 3 HOUR, toDateTime('2024-01-01'))",
            "date_diff('second', CAST('2024-01-01' AS TIMESTAMP)",
        ),
        ("parseDateTimeBestEffort(user_id)", 'CAST(at_timezone(coalesce(IF(regexp_like("users"."user_id",'),
        (
            "dateDiff('day', user_id, created_at)",
            'date_diff(\'day\', CAST("users"."user_id" AS TIMESTAMP), "users"."created_at")',
        ),
        ("CASE user_id WHEN 'a' THEN 1 ELSE 2 END", 'CASE "users"."user_id" WHEN \'a\' THEN 1 ELSE 2 END'),
        ("if(2, 3, 4)", "CASE WHEN CAST(2 AS BOOLEAN) THEN 3 ELSE 4 END"),
        ("NOT properties.enabled", "NOT CAST(json_extract_scalar("),
        ("log(2)", "ln(2)"),
        ("toInt(user_id)", 'TRY_CAST("users"."user_id" AS BIGINT)'),
        ("countDistinctIf(user_id, 1)", "FILTER (WHERE CAST(1 AS BOOLEAN))"),
        ("coalesce(properties.enabled, false)", "coalesce(CAST(json_extract_scalar("),
        ("positionCaseInsensitive(user_id, 'ab')", 'strpos(lower("users"."user_id"), lower('),
        ("lowerUTF8(user_id)", 'lower("users"."user_id")'),
        ("arrayEnumerate([10, 20])", "ROW(CAST(1 AS BIGINT), CAST(cardinality(ARRAY[10, 20]) AS BIGINT))"),
        ("range(1000)", "fail('Trino mode supports arrays of up to 1,000,000 entries"),
        ("arrayEnumerateDense(range(10))", "fail('arrayEnumerateDense supports arrays of up to 10,000 entries"),
        ("arrayEnumerateUniq(range(10))", "fail('arrayEnumerateUniq supports arrays of up to 10,000 entries"),
        ("arrayExists(x -> x > 1, [1, 2])", 'any_match(ARRAY[1, 2], "x" -> ("x" > 1))'),
        ("cutToFirstSignificantSubdomain(user_id)", "array_join(slice(filter(split(lower(trim(TRAILING '.' FROM"),
        ("mapFromArrays([user_id], [1])", "map(__hogql_args[1], __hogql_args[2])"),
        ("equals(length(user_id), '3')", 'length("users"."user_id") = CAST('),
        ("sum(user_id)", 'sum(TRY_CAST("users"."user_id" AS DOUBLE))'),
        ("lengthUTF8(user_id)", 'length("users"."user_id")'),
        ("hex(user_id)", 'to_hex(to_utf8(CAST("users"."user_id" AS VARCHAR)))'),
        ("toUUIDOrDefault(user_id, user_id)", 'coalesce(TRY_CAST("users"."user_id" AS UUID)'),
        ("toFloat(created_at)", 'to_unixtime("users"."created_at")'),
        ("coalesce(user_id, 1)", 'coalesce("users"."user_id", CAST(1 AS VARCHAR))'),
        ("toString([1, 2])", "json_format(CAST(ARRAY[1, 2] AS JSON))"),
        ("created_at = 0", '"users"."created_at" = from_unixtime(CAST(0 AS DOUBLE))'),
        ("_toUInt64(user_id)", 'CAST("users"."user_id" AS BIGINT)'),
        ("_toUInt64(created_at)", 'CAST(to_unixtime("users"."created_at") AS BIGINT)'),
        ("encodeURLComponent(user_id)", 'url_encode("users"."user_id")'),
        ("in(user_id, tuple('one'))", '("users"."user_id" IN (\'one\'))'),
        ("max2(1, 2)", "greatest(1, 2)"),
        ("min2(1, 2)", "least(1, 2)"),
        ("positiveModulo(-3, 2)", "mod(mod(-3, 2) + 2, 2)"),
        ("arrayPopFront([1, 2])", "slice(ARRAY[1, 2], 2, greatest(cardinality(ARRAY[1, 2]) - 1, 0))"),
        ("arrayPopBack([1, 2])", "slice(ARRAY[1, 2], 1, greatest(cardinality(ARRAY[1, 2]) - 1, 0))"),
        ("arrayPushFront([1], 2)", "concat(ARRAY[2], ARRAY[1])"),
        ("arrayPushBack([1], 2)", "concat(ARRAY[1], ARRAY[2])"),
        ("arrayDifference([1, 3])", "__hogql_bound_array[__hogql_index] - __hogql_bound_array[__hogql_index - 1]"),
        ("arrayUniq([1, 1, 2])", "cardinality(array_distinct(ARRAY[1, 1, 2]))"),
        ("arrayWithConstant(2, 7)", "repeat(7, CAST(2 AS BIGINT))"),
        ("base64Encode(user_id)", 'to_base64(to_utf8("users"."user_id"))'),
        ("base64Decode(user_id)", 'from_utf8(from_base64("users"."user_id"))'),
        ("ascii(user_id)", 'from_base(to_hex(substr(to_utf8("users"."user_id"), 1, 1)), 16)'),
        ("left(user_id, 2)", 'substr("users"."user_id", 1, 2)'),
        ("mapContains(mapFromArrays(['a'], [1]), 'a')", "contains(map_keys(map(ARRAY["),
        ("json_agg(user_id)", "json_format(CAST(" + _group_array('array_agg("users"."user_id")') + " AS JSON))"),
        ("string_agg(user_id, ',')", "array_join(" + _group_array('array_agg("users"."user_id")') + ","),
        ("every(length(user_id) > 0)", "bool_and(CAST((length("),
        ("stddevPop(length(user_id))", 'stddev_pop(length("users"."user_id"))'),
        ("varSamp(length(user_id))", 'var_samp(length("users"."user_id"))'),
        ("monthName(created_at)", 'date_format("users"."created_at", \'%M\')'),
        ("toUnixTimestamp64Milli(created_at)", 'CAST(to_unixtime("users"."created_at") * 1000 AS BIGINT)'),
        ("isValidJSON(user_id)", 'TRY(json_parse(CAST("users"."user_id" AS VARCHAR))) IS NOT NULL'),
        ("exp2(3)", "power(2, 3)"),
        ("log1p(3)", "ln(1 + 3)"),
        ("bitAnd(3, 1)", "bitwise_and(3, 1)"),
        ("arrayAvg([1, 2, 3])", "reduce(ARRAY[1, 2, 3], DOUBLE '0'"),
        ("arrayCompact([1, 1, 2])", "element_at(__hogql_result, -1) IS DISTINCT FROM __hogql_value"),
        (
            "arrayEnumerateDense([10, 20, 10])",
            "array_position(transform(array_distinct(slice(__hogql_bound_array",
        ),
        (
            "arrayEnumerateUniq([10, 20, 10], [1, 1, 1])",
            "transform(ARRAY[zip(ARRAY[10, 20, 10], ARRAY[1, 1, 1])], __hogql_bound_array",
        ),
        ("arrayFirstIndex(x -> x > 1, [1, 2])", 'coalesce(array_position(transform(ARRAY[1, 2], "x" ->'),
        (
            "arrayLastIndex(x -> x > 1, [1, 2])",
            'reduce(transform(ARRAY[1, 2], "x" ->',
        ),
        ("arrayRotateLeft([1, 2, 3], 1)", "concat(slice(ARRAY[1, 2, 3]"),
        ("arrayRotateRight([1, 2, 3], 1)", "mod(mod(-(1), cardinality(ARRAY[1, 2, 3]))"),
        ("hasSubstr([1, 2, 3], [2, 3])", "contains_sequence(ARRAY[1, 2, 3], ARRAY[2, 3])"),
        (
            "appendTrailingCharIfAbsent(user_id, '/')",
            "fail('appendTrailingCharIfAbsent expects one character')",
        ),
        ("countMatches(user_id, 'a')", 'cardinality(regexp_extract_all("users"."user_id"'),
        ("countSubstrings(user_id, 'a')", "__hogql_substrings -> IF(length(__hogql_substrings[2])"),
        ("splitByRegexp('-', user_id)", 'regexp_split("users"."user_id"'),
        ("mapContainsKeyLike(mapFromArrays(['a'], [1]), 'a%')", "cardinality(map_filter(map(ARRAY["),
        ("bitTest(4, 2)", "bitwise_and(4, bitwise_left_shift(BIGINT '1', CAST(2 AS INTEGER))) <> 0"),
        ("bitTestAll(6, 1, 2)", "bitwise_and(6, bitwise_left_shift(BIGINT '1', CAST(1 AS INTEGER))) <> 0 AND"),
        ("bitShiftRight(-8, 1)", "bitwise_right_shift_arithmetic(CAST(-8 AS BIGINT), CAST(1 AS INTEGER))"),
        ("bitHammingDistance(5, 1)", "bit_count(bitwise_xor(5, 1), 64)"),
        ("L2Distance([1, 2], [3, 4])", "euclidean_distance(ARRAY[1, 2], ARRAY[3, 4])"),
        ("port('https://example.com', 443)", "coalesce(url_extract_port("),
        ("age('day', created_at, created_at)", "date_diff("),
        ("arrayResize([1, 2], -3, 0)", "concat(repeat(0, greatest(-("),
        ("groupBitAnd(length(user_id))", 'bitwise_and_agg(length("users"."user_id"))'),
        ("domainWithoutWWW('https://www.example.com')", "regexp_replace(coalesce(url_extract_host("),
        ("topLevelDomain('https://www.example.com')", "element_at(split(coalesce(url_extract_host("),
        ("L1Distance([1, 2], [3, 5])", "reduce(zip_with(ARRAY[1, 2], ARRAY[3, 5]"),
        ("L2Norm([3, 4])", "sqrt(dot_product(ARRAY[3, 4], ARRAY[3, 4]))"),
        ("toModifiedJulianDay(created_at)", "date_diff('day', DATE '1858-11-17'"),
        ("fromModifiedJulianDay(60000)", "date_add('day', CAST(60000 AS BIGINT), DATE '1858-11-17')"),
        ("arrayFilter(x -> 0, [1, 2])", 'filter(ARRAY[1, 2], "x" -> CAST(0 AS BOOLEAN))'),
        (
            "arrayFilter((v, d) -> d >= 2, [10, 20], [1, 2])",
            'transform(filter(zip_with(ARRAY[10, 20], ARRAY[1, 2], ("v", "d") -> ROW("v", ("d" >= 2)))',
        ),
        (
            "arrayExists((v, d) -> d, [10, 20], [0, 1])",
            'any_match(zip_with(ARRAY[10, 20], ARRAY[0, 1], ("v", "d") -> CAST("d" AS BOOLEAN))',
        ),
        ("(id > 0) = 1", '(CAST(("users"."id" > 0) AS INTEGER) = 1)'),
        ("1 = (id > 0)", '(1 = CAST(("users"."id" > 0) AS INTEGER))'),
        (
            "(id > 0 AND user_id = 'a') = 1",
            '(CAST(((("users"."id" > 0)) AND (("users"."user_id" = \'a\'))) AS INTEGER) = 1)',
        ),
        ("(id > 0) != 0", '(CAST(("users"."id" > 0) AS INTEGER) != 0)'),
        ("(id > 0) = (id < 5)", '(("users"."id" > 0) = ("users"."id" < 5))'),
        ("isValidUTF8(user_id) = 1", '(CAST(IF("users"."user_id" IS NULL, NULL, true) AS INTEGER) = 1)'),
        ("bitTest(id, 1) = 1", "BIGINT '1', CAST(1 AS INTEGER))) <> 0) AS INTEGER) = 1)"),
        (
            "notEmpty(user_id) = 1",
            '(CAST(("users"."user_id" IS NOT NULL AND "users"."user_id" <> \'\') AS INTEGER) = 1)',
        ),
        ("id = 1", '("users"."id" = 1)'),
        # ClickHouse reads date + n as n days and datetime + n as n seconds, with the number on either side.
        ("toDate(created_at) - 1", "date_add('day', CAST(-(1) AS BIGINT), CAST("),
        (
            "1 + toDate(created_at)",
            'date_add(\'day\', CAST(1 AS BIGINT), CAST("users"."created_at" AS DATE))',
        ),
        ("60 + created_at", 'date_add(\'second\', CAST(60 AS BIGINT), "users"."created_at")'),
        ("minus(toDate(created_at), 1)", "date_add('day', CAST(-(1) AS BIGINT), CAST("),
        ("plus(1, toDate(created_at))", "date_add('day', CAST(1 AS BIGINT), CAST("),
        ("plus(created_at, 60)", 'date_add(\'second\', CAST(60 AS BIGINT), "users"."created_at")'),
        ("(1 + toDate(created_at)) - 1", "date_add('day', CAST(-(1) AS BIGINT), date_add('day', CAST(1 AS BIGINT)"),
        (
            "toDate(created_at) - CAST(id AS Int32)",
            'date_add(\'day\', CAST(-(CAST("users"."id" AS INTEGER)) AS BIGINT)',
        ),
        ("toDate(created_at) - (SELECT max(id) FROM users)", "date_add('day', CAST(-((SELECT max("),
        ("toLastDayOfMonth(created_at) - 1", "date_add('day', CAST(-(1) AS BIGINT), last_day_of_month("),
        ("toMonday(created_at) + 7", "date_add('day', CAST(7 AS BIGINT), CAST(date_trunc('week'"),
        (
            "toDate(created_at) - INTERVAL 2 DAY + id",
            'date_add(\'day\', CAST("users"."id" AS BIGINT), (CAST("users"."created_at" AS DATE) - ',
        ),
        ("INTERVAL 1 MONTH + toDate(created_at) - 1", "date_add('day', CAST(-(1) AS BIGINT), ("),
        ("minus(toDate(created_at), INTERVAL 27 DAY) + id", 'date_add(\'day\', CAST("users"."id" AS BIGINT), '),
        (
            "minOrDefaultIf(toDate(created_at) + toIntervalDay(toNullable(id)), id > 1)",
            'FILTER (WHERE (("users"."id" > 1))), NULL)',
        ),
        ("now('UTC')", "SELECT at_timezone(now(), "),
        (
            "toDateTime64(id, 3, 'UTC')",
            'SELECT CAST(at_timezone(from_unixtime_nanos(CAST(CAST("users"."id" AS DECIMAL(38, 9)) * 1000000000 AS BIGINT)), ',
        ),
        (
            "toDateTime64(id, 6)",
            'CAST(from_unixtime_nanos(CAST(CAST("users"."id" AS DECIMAL(38, 9)) * 1000000000 AS BIGINT)) AS TIMESTAMP(6))',
        ),
        (
            "anyHeavy(id)",
            'coalesce(element_at(map_keys(approx_most_frequent(1, CAST("users"."id" AS BIGINT), 10)), 1), BIGINT \'0\')',
        ),
        (
            "anyHeavyIf(user_id, id > 1)",
            'coalesce(element_at(map_keys(approx_most_frequent(1, "users"."user_id", 10) FILTER (WHERE (("users"."id" > 1)))), 1), \'\')',
        ),
        (
            "anyHeavy(user_id) FILTER (WHERE id > 1)",
            'approx_most_frequent(1, "users"."user_id", 10) FILTER (WHERE (("users"."id" > 1)))',
        ),
        (
            "anyHeavyIf(user_id, id > 1) FILTER (WHERE id > 2)",
            'FILTER (WHERE (("users"."id" > 1)) AND (("users"."id" > 2)))',
        ),
        ("any(user_id) FILTER (WHERE id > 2)", 'arbitrary("users"."user_id") FILTER (WHERE ((("users"."id" > 2))))'),
        (
            "anyLast(user_id) FILTER (WHERE id > 2)",
            'arbitrary("users"."user_id") FILTER (WHERE ((("users"."id" > 2))))',
        ),
        (
            "stddevPop(id) FILTER (WHERE id)",
            'stddev_pop("users"."id") FILTER (WHERE ((CAST("users"."id" AS BOOLEAN))))',
        ),
        (
            "anyIf(user_id, id > 1) FILTER (WHERE id > 2)",
            'arbitrary("users"."user_id") FILTER (WHERE ((("users"."id" > 1)) AND (("users"."id" > 2))))',
        ),
        (
            "argMax(user_id, created_at) FILTER (WHERE id > 2)",
            'max_by("users"."user_id", "users"."created_at") FILTER (WHERE ((("users"."id" > 2))))',
        ),
        (
            "argMinIf(user_id, created_at, id > 1) FILTER (WHERE id > 2)",
            'min_by("users"."user_id", "users"."created_at") FILTER (WHERE ((("users"."id" > 1)) AND (("users"."id" > 2))))',
        ),
        (
            "quantile(0.9)(id) FILTER (WHERE id > 2)",
            'approx_percentile("users"."id", DOUBLE \'0.9\') FILTER (WHERE ((("users"."id" > 2))))',
        ),
        (
            "uniq(user_id) FILTER (WHERE id > 2)",
            'count(DISTINCT "users"."user_id") FILTER (WHERE ((("users"."id" > 2))))',
        ),
        ("groupBitOr(id) FILTER (WHERE id > 2)", 'bitwise_or_agg("users"."id") FILTER (WHERE ((("users"."id" > 2))))'),
        ("groupArray(user_id) FILTER (WHERE id > 2)", 'array_agg("users"."user_id") FILTER (WHERE'),
        ("COUNTDISTINCT(id) FILTER (WHERE id > 2)", 'count(DISTINCT "users"."id") FILTER (WHERE ("users"."id" > 2))'),
        ("anyLastIf(user_id, id)", 'arbitrary("users"."user_id") FILTER (WHERE CAST("users"."id" AS BOOLEAN))'),
        ("array_agg(user_id) FILTER (WHERE id > 2)", 'array_agg("users"."user_id") FILTER (WHERE'),
        (
            "median(id) FILTER (WHERE id > 2)",
            'approx_percentile("users"."id", 0.5) FILTER (WHERE ((("users"."id" > 2))))',
        ),
        (
            "anyHeavy(toNullable(user_id))",
            'SELECT element_at(map_keys(approx_most_frequent(1, "users"."user_id", 10)), 1) FROM',
        ),
        (
            "multiMatchAnyIndex(max(user_id), ['a', 'b'])",
            'SELECT element_at(transform(ARRAY[max("users"."user_id")], __hogql_haystack -> '
            "CASE WHEN __hogql_haystack IS NULL THEN NULL WHEN regexp_like(__hogql_haystack, ",
        ),
        (
            "multiMatchAnyIndex(user_id, [user_id])",
            'element_at(transform(ARRAY[ROW("users"."user_id", ARRAY["users"."user_id"])], __hogql_match -> IF(__hogql_match[1] IS NULL, NULL, array_position(',
        ),
        (
            "JSONExtract(properties, user_id, 'Nullable(Float64)')",
            'TRY(CAST(json_extract_scalar(json_extract("users"."properties", concat(\'$[\', json_format(CAST(CAST("users"."user_id" AS VARCHAR) AS JSON)), \']\')), \'$\') AS DOUBLE)), CAST(NULL AS DOUBLE))',
        ),
        ("JSONExtract(properties, 'a', 'Float64')", "AS DOUBLE)), CAST(0 AS DOUBLE))"),
        (
            "if(1 = 1, empty(''), notEmpty('a')) + 1",
            "(CAST(CASE WHEN (1 = 1) THEN ('' IS NULL OR '' = '') ELSE ('a' IS NOT NULL AND 'a' <> '') END AS INTEGER) + 1)",
        ),
        (
            "if(id > 0, 1, user_id = 'a')",
            'CASE WHEN ("users"."id" > 0) THEN 1 ELSE CAST(("users"."user_id" = \'a\') AS INTEGER) END',
        ),
        (
            "multiIf(id > 0, 1, id < 0, match(user_id, 'a'), 0)",
            'THEN 1 WHEN ("users"."id" < 0) THEN CAST(regexp_like("users"."user_id", \'a\') AS INTEGER) ELSE 0 END',
        ),
        (
            "coalesce(empty(''), empty('a')) + 1",
            "(CAST(coalesce(('' IS NULL OR '' = ''), ('a' IS NULL OR 'a' = '')) AS INTEGER) + 1)",
        ),
        (
            "created_at - (now() - created_at) * 2",
            '("users"."created_at" - ((now() - "users"."created_at") * 2))',
        ),
        (
            "toDate(created_at) - (today() - toDate(created_at))",
            '(CAST("users"."created_at" AS DATE) - (CURRENT_DATE - CAST("users"."created_at" AS DATE)))',
        ),
        (
            "created_at - if(id > 0, now() - created_at, now() - created_at)",
            '("users"."created_at" - CASE WHEN',
        ),
        (
            "max(created_at) - avg(now() - created_at)",
            '(max("users"."created_at") - avg((now() - "users"."created_at")))',
        ),
        ("0.1 + 0.2", "(DOUBLE '0.1' + DOUBLE '0.2')"),
        ("arrayResize([empty('')], 3)", "repeat(FALSE, "),
        ("toDate(created_at) + if(1 = 1, empty(user_id), empty('a'))", "date_add('day', CAST(CAST(CASE WHEN"),
        ("toDate(created_at) - empty(user_id)", 'date_add(\'day\', CAST(-(CAST(("users"."user_id" IS NULL'),
        ("intDiv(if(1 = 1, empty(user_id), empty('a')), 2)", "(CAST(CASE WHEN"),
        ("anyHeavy(if(1 = 1, empty(user_id), empty('a')))", "approx_most_frequent(1, CAST(CASE WHEN"),
        ("roundBankers(2.45, 1)", "abs(__hogql_round_value - floor(__hogql_round_value)) = 0.5"),
    ],
)
def test_prints_core_trino_expression_mappings(expression: str, expected: str) -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(parse_select(f"SELECT {expression} FROM users"), context, "trino")

    assert expected in sql


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            "WITH a AS (SELECT arraySort([3, 1, 2]) AS xs) SELECT intDiv(length(xs) + 1, 2) FROM a",
            '(CAST((cardinality("a"."xs") + 1) AS BIGINT) / CAST(2 AS BIGINT))',
        ),
        (
            "SELECT intDiv(t % 7, 2) FROM (SELECT arrayJoin(range(0, 10)) AS t FROM users)",
            "CAST(MOD(",
        ),
        (
            "SELECT d + 1 FROM (SELECT toDate('2024-01-01') AS d UNION ALL SELECT toDateTime('2024-01-01 00:00:00') AS d)",
            "date_add('second'",
        ),
        (
            "SELECT (SELECT toDate('2024-01-01') UNION ALL SELECT toDateTime('2024-01-01 00:00:00') LIMIT 1) + 1",
            "date_add('second'",
        ),
        (
            "WITH a AS (SELECT [toDate('2024-01-01')] AS days) SELECT days[1] + 1 FROM a",
            'date_add(\'day\', CAST(1 AS BIGINT), element_at("a"."days", 1))',
        ),
        (
            "WITH a AS (SELECT [toDate('2024-01-01')] AS days) SELECT arrayJoin(days) + 1 FROM a",
            'date_add(\'day\', CAST(1 AS BIGINT), "__trino_array_function_0"."value_0")',
        ),
        (
            "SELECT sumIf(id, flagged.is_active = 1) FROM flagged",
            'FILTER (WHERE (CAST("flagged"."is_active" AS INTEGER) = 1))',
        ),
        (
            "SELECT sumIf(id, f.is_active != 0) FROM flagged AS f",
            'FILTER (WHERE (CAST("f"."is_active" AS INTEGER) != 0))',
        ),
        ("SELECT sumIf(id, flagged.score = 1) FROM flagged", 'FILTER (WHERE ("flagged"."score" = 1))'),
        # A view over another view still holds the boolean expression from the innermost body.
        ("SELECT is_active = 1 FROM rollup", '(CAST("rollup"."is_active" AS INTEGER) = 1)'),
        ("SELECT any_active = 1 FROM rollup", '(CAST("rollup"."any_active" AS INTEGER) = 1)'),
        ("SELECT max(is_active) = 1 FROM flagged", '(CAST(max("flagged"."is_active") AS INTEGER) = 1)'),
        ("SELECT x = 1 FROM (SELECT argMax(is_active, id) AS x FROM flagged)", '(CAST("x" AS INTEGER) = 1)'),
        ("WITH c AS (SELECT min(is_active) AS x FROM flagged) SELECT x = 1 FROM c", '(CAST("c"."x" AS INTEGER) = 1)'),
        ("SELECT max(score) = 1 FROM flagged", '(max("flagged"."score") = 1)'),
        ("SELECT flag = 1 FROM json_flags", '(CAST("json_flags"."flag" AS INTEGER) = 1)'),
        ("SELECT id FROM copy_history WHERE NOT is_copy", 'WHERE (NOT CAST("copy_history"."is_copy" AS BOOLEAN))'),
        (
            "SELECT x FROM (SELECT is_active AS x FROM flagged UNION ALL SELECT 2 AS x) WHERE x",
            'WHERE CAST("x" AS BOOLEAN)',
        ),
        (
            "WITH u AS (SELECT is_active FROM flagged UNION ALL SELECT 2 AS is_active) SELECT u.is_active FROM u",
            'CAST("flagged"."is_active" AS BIGINT) AS "is_active"',
        ),
        (
            "SELECT properties.color FROM (SELECT properties FROM users)",
            'json_extract_scalar("properties", \'$["color"]\')',
        ),
        (
            "SELECT p.color FROM (SELECT properties AS p FROM users)",
            'json_extract_scalar("p", \'$["color"]\')',
        ),
        (
            "WITH c AS (SELECT properties FROM users) SELECT q.properties.color FROM (SELECT properties FROM c) AS q",
            'json_extract_scalar("q"."properties", \'$["color"]\')',
        ),
    ],
)
def test_derived_column_types_reach_type_dependent_lowerings(query: str, expected: str) -> None:
    context = _context_with_trino_table()
    assert context.database is not None
    context.database.tables.add_child(
        TableNode(
            name="flagged",
            table=SavedQuery(
                id="flagged",
                name="flagged",
                query="SELECT id, id > 0 AND user_id != '' AS is_active, id AS score FROM users",
                # Saved view columns come from ClickHouse, which reports a boolean expression as UInt8.
                fields={
                    "id": IntegerDatabaseField(name="id"),
                    "is_active": IntegerDatabaseField(name="is_active"),
                    "score": IntegerDatabaseField(name="score"),
                },
            ),
        )
    )
    context.database.tables.add_child(
        TableNode(
            name="rollup",
            table=SavedQuery(
                id="rollup",
                name="rollup",
                query="SELECT id, is_active, max(is_active) AS any_active FROM flagged GROUP BY id, is_active",
                fields={
                    "id": IntegerDatabaseField(name="id"),
                    "is_active": IntegerDatabaseField(name="is_active"),
                    "any_active": IntegerDatabaseField(name="any_active"),
                },
            ),
        )
    )

    context.database.tables.add_child(
        TableNode(
            name="json_flags",
            table=SavedQuery(
                id="json_flags",
                name="json_flags",
                query="SELECT isValidJSON(user_id) AS flag FROM users",
                fields={"flag": BooleanDatabaseField(name="flag")},
            ),
        )
    )
    context.database.tables.add_child(
        TableNode(
            name="copies",
            table=SavedQuery(
                id="copies",
                name="copies",
                query="SELECT id, toBool(id) AS is_copy FROM users UNION ALL SELECT id, ifNull(id > 0, 0) AS is_copy FROM users",
                fields={"id": IntegerDatabaseField(name="id"), "is_copy": BooleanDatabaseField(name="is_copy")},
            ),
        )
    )
    context.database.tables.add_child(
        TableNode(
            name="copy_history",
            table=SavedQuery(
                id="copy_history",
                name="copy_history",
                query="SELECT c.id AS id, c.is_copy AS is_copy FROM copies AS c",
                fields={"id": IntegerDatabaseField(name="id"), "is_copy": BooleanDatabaseField(name="is_copy")},
            ),
        )
    )
    sql, _ = prepare_and_print_ast(parse_select(query), context, "trino")

    assert expected in sql


@pytest.mark.parametrize(
    "query",
    [
        "SELECT p.key FROM (SELECT properties.nested AS p FROM users)",
        "WITH c AS (SELECT properties.nested AS p FROM users) SELECT q.p.key FROM (SELECT p FROM c) AS q",
        "SELECT properties.key FROM (SELECT properties.nested AS properties FROM users)",
        "SELECT p.key FROM (SELECT properties AS p FROM users UNION ALL SELECT properties.nested AS p FROM users)",
        "SELECT q.properties.key FROM (SELECT b.properties, a.properties FROM users AS a "
        "JOIN (SELECT id, properties.nested AS properties FROM users) AS b ON a.id = b.id) AS q",
        "SELECT r.p.key FROM users AS l "
        "LEFT ANY JOIN (SELECT id, properties.nested AS p FROM users) AS r ON l.id = r.id",
    ],
)
def test_rejects_property_read_on_a_value_a_subquery_already_extracted(query: str) -> None:
    with pytest.raises(TrinoLoweringError, match="TRINO_PROPERTY_NOT_LOWERED"):
        prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")


def test_drops_clickhouse_global_distribution_modifiers() -> None:
    membership_query = parse_select("SELECT user_id FROM users WHERE user_id IN ['a']")
    assert isinstance(membership_query, ast.SelectQuery)
    assert isinstance(membership_query.where, ast.CompareOperation)
    membership_query.where.op = ast.CompareOperationOp.GlobalIn
    membership_sql, _ = prepare_and_print_ast(
        membership_query,
        _context_with_trino_table(),
        "trino",
    )
    assert "GLOBAL" not in membership_sql
    assert '"users"."user_id" IN (\'a\')' in membership_sql

    query = parse_select("SELECT users.user_id FROM users LEFT JOIN users AS other ON users.user_id = other.user_id")
    assert isinstance(query, ast.SelectQuery)
    assert isinstance(query.select_from, ast.JoinExpr)
    assert query.select_from.next_join is not None
    query.select_from.next_join.join_type = "GLOBAL LEFT JOIN"
    join_sql, _ = prepare_and_print_ast(query, _context_with_trino_table(), "trino")
    assert "GLOBAL" not in join_sql
    assert "LEFT JOIN" in join_sql


def _context_with_decimal_ledger() -> HogQLContext:
    database = Database(include_posthog_tables=False)
    database.tables.add_child(
        TableNode(
            name="ledger",
            table=DirectTrinoTable(
                name="ledger",
                fields={
                    "id": IntegerDatabaseField(name="id", nullable=False),
                    "amount": DecimalDatabaseField(name="amount", nullable=True, scale=2),
                    "rate": DecimalDatabaseField(name="rate", nullable=True, scale=8),
                },
                external_data_source_id="source-id",
                trino_catalog="ducklake",
                trino_schema="finance",
                trino_table_name="ledger",
                has_complete_columns=True,
            ),
        )
    )
    return HogQLContext(
        database=database,
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        limit_top_select=False,
        restricted_properties=set(),
    )


def _shared_projection_chain(depth: int) -> str:
    layers = ["c0 AS (SELECT amount AS x FROM ledger)"] + [
        f"c{level} AS (SELECT coalesce(x, x) AS x FROM c{level - 1})" for level in range(1, depth + 1)
    ]
    return f"WITH {', '.join(layers)} SELECT multiplyDecimal(x, toDecimal(1, 2)) FROM c{depth}"


@pytest.mark.parametrize(
    ("query", "scale"),
    [
        ("SELECT multiplyDecimal(amount, rate) FROM ledger", 8),
        ("SELECT multiplyDecimal(toDecimal(-1.0, 4), multiplyDecimal(amount, rate)) FROM ledger", 8),
        ("SELECT multiplyDecimal(divideDecimal(amount, rate), amount) FROM ledger", 8),
        (
            "SELECT multiplyDecimal(v, 1) FROM (SELECT amount AS v FROM ledger UNION ALL SELECT rate AS v FROM ledger)",
            8,
        ),
        (_shared_projection_chain(32), 2),
        ("SELECT multiplyDecimal(coalesce(amount, toDecimal(1, 4)), amount) FROM ledger", 4),
        ("SELECT multiplyDecimal(if(id > 0, amount, NULL), amount) FROM ledger", 2),
        ("SELECT multiplyDecimal(a, b) FROM (SELECT amount AS a, rate AS b FROM ledger)", 8),
        (
            "WITH c AS (SELECT *, toDecimal(id / 100, 6) AS share FROM ledger) SELECT multiplyDecimal(amount, share) FROM c",
            6,
        ),
        ("SELECT toDecimal(id, 5) AS share, multiplyDecimal(amount, share) FROM ledger", 5),
        ("SELECT multiplyDecimal(toDecimal(-1.0, 4), roundBankers(multiplyDecimal(amount, rate), 2)) FROM ledger", 8),
        ("SELECT multiplyDecimal(round(amount, 1), toDecimal(1, 1)) FROM ledger", 2),
        ("SELECT multiplyDecimal(rate - coalesce(amount, 0), amount) FROM ledger", 8),
        ("SELECT multiplyDecimal(amount + 1, amount) FROM ledger", 2),
        ("SELECT multiplyDecimal(if(id > 0, amount - rate, least(amount, rate - amount)), amount) FROM ledger", 8),
        ("SELECT multiplyDecimal(greatest(amount, toDecimal(1, 4)), amount) FROM ledger", 4),
    ],
)
def test_multiply_decimal_takes_the_largest_operand_scale(query: str, scale: int) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_decimal_ledger(), "trino")

    assert f"AS DECIMAL(38, {scale}))" in sql


def test_tracks_every_registered_function_without_a_trino_mapping(snapshot: SnapshotAssertion) -> None:
    supported = {
        *TRINO_FUNCTION_HANDLERS_LOWER,
        *TRINO_FUNCTION_RENAMES_LOWER,
        *TRINO_PASSTHROUGH_FUNCTIONS,
        *_SPECIAL_CALLS,
        *(alias.lower() for alias in FUNCTION_ALIASES),
    }
    registries = {
        "scalar": HOGQL_CLICKHOUSE_FUNCTIONS,
        "aggregate": HOGQL_AGGREGATIONS,
        "posthog": HOGQL_POSTHOG_FUNCTIONS,
    }
    unsupported = {
        group: sorted(name for name in registry if name.lower() not in supported)
        for group, registry in registries.items()
    }

    assert unsupported == snapshot


@pytest.mark.parametrize(
    "expression, feature_code",
    [
        ("tuplePlus((1, 2), tuple(1))", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("tuplePlus(('a', 2), ('b', 3))", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("sumArray(user_id)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("sumOrNull(DISTINCT created_at)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("sumForEach(user_id)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("sumMap([1, 2])", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("sumArgMin(id, uuid)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("sumArgMax(id, [1, 2])", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("medianExact(user_id)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("medianExact(DISTINCT id)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("avgWeighted(id, user_id)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("toNullableString(1.5)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("anyHeavy(DISTINCT user_id)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("every(id > 1) FILTER (WHERE id > 2)", "TRINO_AGGREGATE_FILTER_UNSUPPORTED"),
        ("string_agg(user_id, ',') FILTER (WHERE id > 2)", "TRINO_AGGREGATE_FILTER_UNSUPPORTED"),
        ("any(DISTINCT user_id) FILTER (WHERE id > 2)", "TRINO_AGGREGATE_FILTER_UNSUPPORTED"),
        ("countIf() FILTER (WHERE id > 2)", "TRINO_AGGREGATE_FILTER_UNSUPPORTED"),
        ("topK(1)(user_id) FILTER (WHERE id > 2)", "TRINO_AGGREGATE_FILTER_UNSUPPORTED"),
        ("groupUniqArrayArray(0)([1, 2])", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("to_timestamp(1.5)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("lagInFrame(id)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("arrayCumSum([1, NULL])", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("L1Normalize([3, 4])", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("factorial(3.5)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("intDiv(1.5, 2)", "TRINO_INT_DIV_TYPE_UNSUPPORTED"),
        ("roundBankers(1, length(user_id))", "TRINO_ROUND_BANKERS_PRECISION_UNSUPPORTED"),
        ("roundBankers(1, 19)", "TRINO_ROUND_BANKERS_PRECISION_UNSUPPORTED"),
        ("toDecimal(1, 19)", "TRINO_DECIMAL_SCALE_OUT_OF_RANGE"),
        ("accurateCastOrNull(1, 'Decimal32(10)')", "TRINO_CAST_TARGET_UNSUPPORTED"),
        ("arrayZip([1], [2, 3])", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("arrayZip([1], [2], [3], [4], [5], [6])", "TRINO_ARRAY_ZIP_DYNAMIC_UNSUPPORTED"),
        ("extractAllGroups(user_id, user_id)", "TRINO_REGEX_CONSTANT_REQUIRED"),
        (
            "extractAllGroups(user_id, '(a)(b)(c)(d)(e)(f)(g)(h)(i)(j)(k)(l)(m)(n)(o)(p)(q)(r)(s)(t)(u)')",
            "TRINO_REGEX_GROUPS_UNSUPPORTED",
        ),
        ("replaceRegexpOne(user_id, 'a', user_id)", "TRINO_REGEX_CONSTANT_REQUIRED"),
        ("cityHash64(uuid)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("cityHash64(user_id, id)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("cityHash64(18446744073709551615)", "TRINO_FUNCTION_ARGUMENTS_UNSUPPORTED"),
        ("toTypeName(user_id)", "TRINO_FUNCTION_UNSUPPORTED"),
        ("bitNot(id)", "TRINO_FUNCTION_UNSUPPORTED"),
        ("range(1, 10, id)", "TRINO_RANGE_STEP_UNSUPPORTED"),
        ("JSONExtractKeysAndValues(properties, 'Array(Float64)')", "TRINO_JSON_TARGET_TYPE_UNSUPPORTED"),
        ("JSONExtractKeysAndValues(properties, user_id, 'Float64')", "TRINO_JSON_DYNAMIC_PATH_UNSUPPORTED"),
    ],
)
def test_rejects_unsupported_printer_function_variants(expression: str, feature_code: str) -> None:
    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(parse_select(f"SELECT {expression} FROM users"), _context_with_trino_table(), "trino")

    assert error.value.feature_code == feature_code


def test_first_regex_replacement_preserves_capture_indices_and_literal_dollars() -> None:
    context = _context_with_trino_table()
    sql, _ = prepare_and_print_ast(
        parse_select(r"SELECT replaceRegexpOne(user_id, '([a-z])([0-9])', '\\2$\\1') FROM users"), context, "trino"
    )

    assert escape_trino_string(r"(?s)\A(.*?)(([a-z])([0-9]))(.*)\z") in sql
    assert "coalesce(__hogql_match[4], '') || '$' || coalesce(__hogql_match[3], '')" in sql
    assert "__hogql_match[5]" in sql


@pytest.mark.parametrize(
    "pattern, expected",
    [
        ("a[[]1m[]]$", r"a[\[]1m[\]]$"),
        ("[^]x]", r"[^\]x]"),
        (r"[a-z]\\[", r"[a-z]\["),
        ("[[:alpha:]]+", "[[:alpha:]]+"),
        (r"\\Q[\\E[a-z]", r"\Q[\E[a-z]"),
        ("[[:a[[:a", r"[\[:a\[\[:a"),
    ],
)
def test_regex_character_classes_keep_clickhouse_meaning(pattern: str, expected: str) -> None:
    context = _context_with_trino_table()
    sql, _ = prepare_and_print_ast(parse_select(f"SELECT match(user_id, '{pattern}') FROM users"), context, "trino")

    assert f'regexp_like("users"."user_id", {escape_trino_string(expected)})' in sql


@pytest.mark.parametrize(
    "query, required, forbidden",
    [
        (
            "SELECT m['a'] FROM (SELECT JSONExtract(properties, 'Map(String, Float64)') AS m FROM users)",
            'element_at("m"',
            'json_extract_scalar("m"',
        ),
        (
            "WITH b AS (SELECT toDate(now()) - 1 AS latest) "
            "SELECT count() FROM users CROSS JOIN b WHERE toDate(created_at) > b.latest - 14",
            'date_add(\'day\', CAST(-(14) AS BIGINT), "b"."latest")',
            '"b"."latest" - 14',
        ),
        (
            "SELECT toDate(created_at) + late FROM users ARRAY JOIN range(1, 8) AS late",
            'date_add(\'day\', CAST("__trino_unnest_0"."late" AS BIGINT)',
            '+ "__trino_unnest_0"."late"',
        ),
        ("SELECT user_id AS owner FROM users HAVING owner != ''", "WHERE", "HAVING"),
        (
            "SELECT toFloat(user_id) FROM users",
            'TRY_CAST("users"."user_id" AS DOUBLE)',
            'CAST("users"."user_id" AS DOUBLE)',
        ),
        ("SELECT toDate(user_id) FROM users", "TRY", 'CAST("users"."user_id" AS DATE)'),
        # Fractional seconds just before midnight must not round up into the next day.
        ("SELECT toDate(user_id) FROM users", "AS TIMESTAMP(12)", "AS TIMESTAMP)"),
        (
            "SELECT parseDateTimeBestEffort(user_id) FROM users",
            "'(Z|[+-][0-9]{2}:?[0-9]{2})$'",
            "'(Z|[+-][0-9]{2}:[0-9]{2})$'",
        ),
        # HogQL parses with the OrNull variant, so a value no branch can read, such as '', is NULL and not a failed cast.
        (
            "SELECT parseDateTimeBestEffort(user_id) FROM users",
            'with_timezone(TRY_CAST("users"."user_id" AS TIMESTAMP)',
            'with_timezone(CAST("users"."user_id" AS TIMESTAMP)',
        ),
        # A direct Trino table declares its physical types, so a native UUID column keeps pushdown.
        (
            "SELECT 1 FROM users WHERE uuid = toUUID(user_id)",
            '("users"."uuid" = CAST("users"."user_id" AS UUID))',
            "AS VARCHAR",
        ),
        ("SELECT id, NULL AS missing FROM users", 'CAST(NULL AS VARCHAR) AS "missing"', ' NULL AS "missing"'),
        (
            "SELECT NULL AS missing FROM users UNION ALL SELECT NULL AS missing FROM users",
            'CAST(NULL AS VARCHAR) AS "missing"',
            ' NULL AS "missing"',
        ),
        (
            "SELECT toUnixTimestamp(created_at) + 1 AS created_at, fromUnixTimestamp(created_at) AS later FROM users",
            'from_unixtime((CAST(to_unixtime("users"."created_at") AS BIGINT) + 1))',
            'CAST("created_at" AS BIGINT)',
        ),
        (
            "WITH t AS (SELECT created_at AS period_start FROM users) "
            "SELECT toUnixTimestamp(period_start) + 1 AS period_start, fromUnixTimestamp(period_start) AS later FROM t",
            'from_unixtime((CAST(to_unixtime("t"."period_start") AS BIGINT) + 1))',
            'CAST("period_start" AS BIGINT)',
        ),
        # A NaN or fractional float from a rounding function becomes NULL, not a failed Trino cast.
        (
            "SELECT toInt(ceil(divide(a - n, n - a) * n + a)) FROM (SELECT sum(id) AS a, count() AS n FROM users)",
            "__hogql_accurate_cast_value",
            "CAST(ceil(",
        ),
        (
            "SELECT toInt(ceil(plus(multiply(divide(minus(a, n), minus(n, a)), n), a))) "
            "FROM (SELECT sum(id) AS a, count() AS n FROM users)",
            "__hogql_accurate_cast_value",
            "CAST(ceil(",
        ),
        # Trino reads ORDER BY names as output columns first, so the qualifier `t` would read the `0 AS t` column.
        (
            "WITH t AS (SELECT 1 AS x) SELECT x AS x, 0 AS t FROM t ORDER BY x + 0",
            'ORDER BY ("x" + 0)',
            'ORDER BY ("t"."x"',
        ),
        # Float arithmetic over non-null operands stays non-null, so sumOrDefault keeps its 0 default.
        ("SELECT sumOrDefault(1.5 + 1) FROM users WHERE false", "DOUBLE '0'", "NULL)"),
        # nullIf can always return NULL, so sumOrDefault must not invent a 0.
        ("SELECT sumOrDefault(nullIf(true, 1)) FROM users", "NULL)", ", 0)"),
        ("SELECT minOrDefault([empty(user_id)]) FROM users WHERE false", "ARRAY[])", "NULL)"),
        (
            "SELECT [q.d][2] FROM (SELECT now() - created_at AS d FROM users) AS q",
            'SELECT element_at(ARRAY["q"."d"], 2)',
            "__hogql_array_read",
        ),
        # A window's OVER (ORDER BY ...) can't see output aliases, so the alias still expands there.
        (
            "SELECT toStartOfMonth(users.created_at) AS month, count() AS users, sum(count()) OVER (ORDER BY month) AS running FROM users GROUP BY month ORDER BY month",
            'OVER (ORDER BY CAST(date_trunc(\'month\', "users"."created_at") AS DATE) ASC)',
            'OVER (ORDER BY "month"',
        ),
        (
            "SELECT u.created_at AS user_id, u.user_id AS u, row_number() OVER (ORDER BY user_id) AS rn FROM users AS u ORDER BY rn",
            'OVER (ORDER BY "u"."created_at" ASC)',
            'OVER (ORDER BY "user_id"',
        ),
        ("SELECT arrayCumSum(x -> x * 1.0, [1, 2])", "reduce(transform(", "CASE WHEN"),
        # A boolean coalesced with a float stays a float, so toInt maps the fractional result to NULL.
        (
            "SELECT toInt(coalesce(nullIf(true, true), 1.5))",
            "__hogql_accurate_cast_value",
            "CAST(coalesce(CAST(nullif(true, true) AS INTEGER), 1.5) AS BIGINT)",
        ),
        # toInt of a NULL boolean stays NULL instead of becoming 0.
        (
            "SELECT toInt(multiSearchAnyCaseInsensitive(nullIf(user_id, user_id), ['a'])) FROM users",
            "CAST(any_match(",
            "THEN 1 ELSE 0 END",
        ),
        # Adding a float to a datetime keeps it a datetime, so toInt still reads the Unix timestamp.
        (
            "SELECT toInt(created_at + 1.0) FROM users",
            "CAST(to_unixtime(date_add(",
            "__hogql_accurate_cast_value",
        ),
        (
            "SELECT range(1, length(user_id) + 1, 3) FROM users",
            "__hogql_sequence_block * 30000)), 3)",
            "__hogql_sequence_block * 30000)))",
        ),
        (
            "SELECT toFloat(tupleElement(kv, 2)) FROM users ARRAY JOIN JSONExtractKeysAndValuesRaw(user_id) AS kv",
            'TRY_CAST(("__trino_unnest_0"."kv")[2] AS DOUBLE)',
            'CAST(("__trino_unnest_0"."kv")[2] AS DOUBLE)',
        ),
        # ClickHouse returns NULL for a fractional float but truncates a decimal.
        (
            "SELECT toInt(id / 3) FROM users",
            "= truncate(TRY_CAST(__hogql_accurate_cast_value AS DECIMAL(38, 18)))",
            "TRY_CAST(truncate(",
        ),
        ("SELECT toInt(toDecimal(id, 2)) FROM users", "TRY_CAST(truncate(element_at(", "TRY_CAST(truncate(CAST("),
        (
            "SELECT groupArray(user_id) FROM users",
            "SELECT " + _group_array('array_agg("users"."user_id")'),
            "SELECT array_agg(",
        ),
        (
            "SELECT groupArray(user_id) FILTER (WHERE id > 1) FROM users",
            'array_agg("users"."user_id") FILTER (WHERE (("users"."id" > 1)))',
            "SELECT array_agg(",
        ),
        (
            "SELECT groupUniqArrayIf(user_id, id > 1) FROM users",
            _group_array('array_agg(DISTINCT "users"."user_id") FILTER (WHERE (("users"."id" > 1)))'),
            "SELECT array_agg(",
        ),
        ("SELECT groupArray(2)(user_id) FROM users", "SELECT slice(coalesce(filter(array_agg(", "SELECT array_agg("),
        (
            "SELECT groupArray(user_id) OVER (ORDER BY id) FROM users",
            'SELECT coalesce(filter(array_agg("users"."user_id") OVER (',
            "SELECT array_agg(",
        ),
        ("SELECT json_agg(user_id) FROM users", "CAST(coalesce(filter(array_agg(", "CAST(array_agg("),
        (
            "SELECT m[user_id] FROM (SELECT if(id > 0, map('a', 'x'), NULL) AS m, user_id FROM users)",
            'IF(contains(map_keys("m"), "user_id"), element_at("m", "user_id"), '
            'IF("m" IS NULL OR "user_id" IS NULL, NULL, \'\'))',
            "__hogql_map_read",
        ),
        (
            "SELECT toDecimal(-1.125, 2)",
            "TRY_CAST(TRY_CAST(truncate(IF(typeof(__hogql_accurate_cast_value) = 'real', "
            "CAST(__hogql_accurate_cast_value AS REAL) * REAL '1e2', "
            "CAST(__hogql_accurate_cast_value AS DOUBLE) * DOUBLE '1e2')) AS BIGINT) * DECIMAL '0.01'",
            "TRY_CAST(__hogql_accurate_cast_value AS DECIMAL(38, 2))",
        ),
        (
            "SELECT toDecimal(user_id, 2) FROM users",
            "truncate(TRY_CAST(__hogql_accurate_cast_value AS DECIMAL(38, 18)), 2)",
            "TRY_CAST(__hogql_accurate_cast_value AS DECIMAL(38, 2))",
        ),
        (
            "SELECT toDecimal(1 / 0, 8)",
            "BETWEEN DECIMAL '-92233720368.54775808' AND DECIMAL '92233720368.54775807'",
            "CAST((CAST(1 AS DOUBLE) / CAST(0 AS DOUBLE)) AS DECIMAL(38, 8))",
        ),
        # Trino rejects SELECT DISTINCT ordered by an unselected expression, so each distinct row keeps its first match.
        (
            "SELECT DISTINCT user_id FROM users ORDER BY created_at DESC",
            'row_number() OVER (PARTITION BY "users"."user_id" ORDER BY "users"."created_at" DESC)',
            "DISTINCT",
        ),
        # An explicit alias wins over a later column of the same name, as in ClickHouse.
        (
            "SELECT a.id AS user_id, b.user_id FROM users AS a JOIN users AS b ON a.id + b.id = 3 "
            "WHERE user_id > 1 ORDER BY user_id",
            'WHERE ("a"."id" > 1) ORDER BY 1 ASC',
            "ORDER BY 2",
        ),
        (
            "SELECT a.id AS user_id, b.user_id, count() FROM users AS a JOIN users AS b ON a.id + b.id = 3 "
            "GROUP BY user_id, b.user_id",
            "GROUP BY 1, 2",
            "GROUP BY 2, 2",
        ),
        # A subquery that projects one name twice is ambiguous to Trino. ClickHouse keeps the first column as `id`.
        (
            "SELECT id FROM (SELECT a.id, b.id FROM users AS a JOIN users AS b ON a.user_id = b.user_id)",
            '"b"."id" AS "__hogql_duplicate_id_1"',
            '"b"."id" FROM',
        ),
        (
            "SELECT id FROM (SELECT 1 AS __hogql_duplicate_id_2, a.id, b.id "
            "FROM users AS a JOIN users AS b ON a.user_id = b.user_id)",
            '"b"."id" AS "__hogql_duplicate_id_3"',
            '"b"."id" AS "__hogql_duplicate_id_2"',
        ),
        (
            "SELECT id FROM (SELECT a.id, b.user_id AS id FROM users AS a JOIN users AS b ON a.user_id = b.user_id)",
            '"a"."id" AS "__hogql_duplicate_id_1"',
            '"b"."user_id" AS "__hogql_duplicate_id_',
        ),
        (
            "WITH cm AS (SELECT id, user_id AS x FROM users) SELECT cm.*, cm.x FROM cm",
            'SELECT "cm"."id", "cm"."x", "cm"."x" AS "x" FROM "cm"',
            '"cm"."x" AS "x", "cm"."x" AS "x"',
        ),
        # Trino rejects an aggregate inside a lambda, so the aggregate is computed outside and passed in.
        (
            "SELECT groupArray(id) AS ids, arrayMap(i -> ids[i], range(1, 3)) AS r FROM users",
            "element_at(transform(ARRAY[ROW("
            + _group_array('array_agg("users"."id")')
            + ")], __hogql_aggregates_0 -> transform(",
            '"i" -> element_at(array_agg(',
        ),
        (
            "SELECT arrayFilter(x -> x > avg(id), groupArray(id)) FROM users",
            "__hogql_aggregates_0 -> filter(__hogql_aggregates_0[2], ",
            '"x" -> ("x" > avg(',
        ),
        # Trino has no sum() or avg() over varchar, so property and text values are summed as numbers.
        (
            "SELECT sumIf(user_id, 1) FROM users",
            'sum(TRY_CAST("users"."user_id" AS DOUBLE)) FILTER (WHERE CAST(1 AS BOOLEAN))',
            'sum("users"."user_id")',
        ),
        (
            "SELECT avgIf(properties.amount, id) FROM users",
            'avg(CAST(json_extract_scalar("users"."properties", \'$["amount"]\') AS DOUBLE)) FILTER',
            "avg(json_extract_scalar(",
        ),
        (
            "SELECT sumIf(properties.amount, id > 0) FROM users",
            'sum(CAST(json_extract_scalar("users"."properties", \'$["amount"]\') AS DOUBLE)) FILTER',
            "sum(json_extract_scalar(",
        ),
        (
            "SELECT avg(properties.amount) FROM users",
            'avg(CAST(json_extract_scalar("users"."properties", \'$["amount"]\') AS DOUBLE))',
            "avg(json_extract_scalar(",
        ),
        ("SELECT avgIf(user_id, id > 0) FROM users", 'avg(TRY_CAST("users"."user_id" AS DOUBLE)) FILTER', 'avg("users'),
        (
            "SELECT sum(coalesce(properties.amount, 0)) FROM users",
            "sum(TRY_CAST(coalesce(json_extract_scalar(",
            "sum(coalesce(",
        ),
        # ClickHouse filters on any non-zero number, but a Trino filter clause must be a boolean.
        ("SELECT user_id FROM users WHERE id % 2", 'WHERE CAST(MOD("users"."id", 2) AS BOOLEAN)', "WHERE MOD("),
        (
            "SELECT user_id FROM users PREWHERE length(user_id)",
            'WHERE CAST(length("users"."user_id") AS BOOLEAN)',
            "WHERE length(",
        ),
        (
            "SELECT user_id FROM users GROUP BY user_id HAVING count()",
            "HAVING CAST(count(*) AS BOOLEAN)",
            "HAVING count(*)",
        ),
        (
            "SELECT users.id FROM users JOIN users AS other ON position(other.user_id, users.user_id)",
            'ON CAST(strpos("other"."user_id", "users"."user_id") AS BOOLEAN)',
            "ON strpos(",
        ),
        (
            "SELECT user_id FROM users QUALIFY row_number() OVER (PARTITION BY user_id ORDER BY id) - 1",
            'WHERE CAST("__hogql_trino_source_0"."__hogql_qualify_0" AS BOOLEAN)',
            'WHERE "__hogql_trino_source_0"',
        ),
    ],
)
def test_lowers_clickhouse_semantics_trino_rejects(query: str, required: str, forbidden: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")

    assert required in sql
    assert forbidden not in sql.replace(required, "")


def test_deeply_nested_arithmetic_prints_without_repeated_type_lookups() -> None:
    expression = "id"
    for _ in range(22):
        expression = f"coalesce({expression} + 1, 0)"

    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT {expression} FROM users"), _context_with_trino_table(), "trino"
    )

    assert sql.count("coalesce(") == 22


def test_first_regex_replacement_preserves_inline_flags() -> None:
    context = _context_with_trino_table()
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT replaceRegexpOne(user_id, '(?i)a', 'b') FROM users"), context, "trino"
    )

    assert escape_trino_string(r"(?s)\A(.*?)((?i)a)(.*)\z") in sql


@pytest.mark.parametrize(
    "query, expected",
    [
        ("SELECT (user_id AS inner_name) AS result FROM users", 'AS "result"'),
        ("SELECT user_id FROM users GROUP BY user_id HAVING count() > 0 AS keep", "HAVING (count(*) > 0)"),
    ],
)
def test_omits_expression_aliases_outside_select_projections(query: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")
    assert expected in sql
    assert 'AS "inner_name"' not in sql
    assert 'AS "keep"' not in sql


def test_coerces_strict_trino_types_after_property_lowering() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT properties.duration / 1000, sum(properties.amount), properties.failed = true, "
            "created_at >= '2026-04-01' FROM users"
        ),
        context,
        "trino",
    )

    assert 'CAST(json_extract_scalar("users"."properties", \'$["duration"]\') AS DOUBLE) / CAST(1000 AS DOUBLE)' in sql
    assert 'sum(CAST(json_extract_scalar("users"."properties", \'$["amount"]\') AS DOUBLE))' in sql
    assert 'CAST(json_extract_scalar("users"."properties", \'$["failed"]\') AS BOOLEAN) = true' in sql
    assert '"users"."created_at" >= CAST(\'2026-04-01\' AS TIMESTAMP)' in sql


def test_prints_iso_datetime_and_heterogeneous_concat_for_trino() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT toDateTime('2025-06-03T12:00:34.000Z'), concat('ticket-', length(user_id)) FROM users"),
        context,
        "trino",
    )

    assert "CAST(from_iso8601_timestamp('2025-06-03T12:00:34.000Z') AS TIMESTAMP)" in sql
    assert 'concat(CAST(\'ticket-\' AS VARCHAR), CAST(length("users"."user_id") AS VARCHAR))' in sql


def test_preserves_date_return_type_for_trino_date_truncation() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT toStartOfMonth(created_at), toStartOfDay(created_at) FROM users"),
        _context_with_trino_table(),
        "trino",
    )

    assert 'CAST(date_trunc(\'month\', "users"."created_at") AS DATE)' in sql
    assert 'date_trunc(\'day\', "users"."created_at")' in sql
    assert 'CAST(date_trunc(\'day\', "users"."created_at") AS DATE)' not in sql


def test_uses_trino_array_cardinality_and_lax_json_paths() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT length(arrayDistinct([1, 1])), JSON_VALUE(properties, '$.items'), "
            "JSON_VALUE(properties, 'strict $.items') FROM users"
        ),
        context,
        "trino",
    )

    assert "cardinality(array_distinct(ARRAY[1, 1]))" in sql
    assert 'json_value("users"."properties", \'lax $.items\')' in sql
    assert 'json_value("users"."properties", \'strict $.items\')' in sql


def test_preserves_clickhouse_json_array_indexing() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT JSONExtractString(user_id, 'key.with.dot', 2), "
            "JSONExtractRaw(properties, length(user_id)), "
            "JSONExtract(properties, 1, 'Map(String, String)'), "
            "JSONHas(properties, 1), JSONLength(properties, 1), "
            "JSONExtractKeys(properties, 1), JSONExtractRaw(properties, 'items', 1), "
            "JSONExtractRaw(properties, 1, 1) FROM users"
        ),
        context,
        "trino",
    )

    assert "element_at(CAST(json_extract(" in sql
    assert "AS ARRAY(JSON)), 2)" in sql
    assert 'AS ARRAY(JSON)), CAST(length("users"."user_id") AS INTEGER))' in sql
    assert sql.count("element_at(") == 9
    assert 'CAST(json_extract("users"."properties", \'$["items"]\') AS ARRAY(JSON))' in sql
    assert 'json_extract("users"."user_id", \'$["key.with.dot"]\')' in sql
    assert "CAST(TRY(element_at(" in sql
    assert context.values == {}


@pytest.mark.parametrize("operator", ["+", "-", "*", "/", "%"])
def test_chained_arithmetic_keeps_only_used_parameters(operator: str) -> None:
    context = _context_with_trino_table()
    terms = [f"JSONExtractFloat(user_id, 'metric_{index}')" for index in range(6)]

    sql, _ = prepare_and_print_ast(parse_select(f"SELECT {f' {operator} '.join(terms)} FROM users"), context, "trino")

    assert context.values == {}
    rendered_terms = [
        'coalesce(TRY(CAST(json_extract_scalar("users"."user_id", '
        f"'$[\"metric_{index}\"]') AS DOUBLE)), CAST(0 AS DOUBLE))"
        for index in range(6)
    ]
    expected = rendered_terms[0]
    for term in rendered_terms[1:]:
        if operator == "/":
            expected = f"(CAST({expected} AS DOUBLE) / CAST({term} AS DOUBLE))"
        elif operator == "%":
            expected = f"MOD({expected}, {term})"
        else:
            expected = f"({expected} {operator} {term})"
    assert sql == f'SELECT {expected} FROM "ducklake"."analytics"."users" AS "users"'


@pytest.mark.parametrize("function", ["toInt", "toIntOrDefault", "toIntOrZero", "_toUInt64"])
def test_nested_integer_conversions_keep_only_used_parameters(function: str) -> None:
    context = _context_with_trino_table()
    expression = "'7'"
    for _ in range(6):
        argument = f"toString({expression})" if function == "toIntOrZero" else expression
        expression = f"{function}({argument})"

    sql, _ = prepare_and_print_ast(parse_select(f"SELECT {expression}"), context, "trino")

    assert context.values == {}
    sql, values = convert_pyformat_placeholders(sql, context.values)
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql, values).fetchone() == (7,)


@pytest.mark.parametrize(
    "expression",
    [
        "argMaxIf(10, 20, 1)",
        "argMinIf(10, 20, 1)",
        "groupArrayIf(10, 1)",
        "groupUniqArrayIf(10, 1)",
        "quantileIf(0.5)(10, 1)",
        "quantileIf(0.5)(10, 1) OVER ()",
        "sumIf(10, 1) OVER ()",
        "countIf(1) OVER ()",
    ],
)
def test_conditional_aggregates_coerce_numeric_predicates(expression: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(f"SELECT {expression}"), _context_with_trino_table(), "trino")

    assert "CAST(1 AS BOOLEAN)" in sql
    if "OVER" in expression:
        assert "FILTER" not in sql


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("[0-9]+", ["12", "34"]),
        ("([a-z])([0-9]+)", ["a", "b"]),
        ("(?:[a-z])[0-9]+", ["a12", "b34"]),
    ],
)
@pytest.mark.parametrize("dynamic", [False, True])
def test_extract_all_uses_first_capture_or_entire_match(pattern: str, expected: list[str], dynamic: bool) -> None:
    context = _context_with_trino_table()
    query = (
        "SELECT extractAll('a12 b34', pattern) FROM (SELECT {pattern} AS pattern)"
        if dynamic
        else "SELECT extractAll('a12 b34', {pattern})"
    )
    sql, _ = prepare_and_print_ast(
        parse_select(query, placeholders={"pattern": ast.Constant(value=pattern)}),
        context,
        "trino",
    )

    sql, values = convert_pyformat_placeholders(sql, context.values)
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql, values).fetchone() == (expected,)


def test_lowers_event_property_backed_fields_to_the_physical_json_column() -> None:
    context = HogQLContext(
        database=Database(include_posthog_tables=True),
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        trino_table_locators={
            "events": ("tenant", "posthog", "events"),
            "raw_groups": ("tenant", "posthog", "groups"),
        },
    )

    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT events.`$session_id`, events.`$window_id`, events.`$group_0`, cityHash64(`$group_2`), group_1.key"
            " FROM events"
        ),
        context,
        "trino",
    )

    for key in ("$session_id", "$window_id", "$group_0"):
        assert f'json_extract_scalar("tenant"."posthog"."events"."properties", \'$["{key}"]\')' in sql
    assert 'ch_cityhash64(json_extract_scalar("tenant"."posthog"."events"."properties", \'$["$group_2"]\'))' in sql
    assert (
        'json_extract_scalar("tenant"."posthog"."events"."properties", \'$["$group_1"]\') = "events__group_1"."key"'
        in sql
    )
    assert 'WHERE ("tenant"."posthog"."groups"."group_type_index" = 1)' in sql
    assert context.values == {}


def test_lowers_event_element_materializations_to_the_physical_chain() -> None:
    context = HogQLContext(
        database=Database(include_posthog_tables=True),
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        trino_table_locators={"events": ("tenant", "posthog", "events")},
    )

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT elements_chain_href, elements_chain_ids FROM events"),
        context,
        "trino",
    )

    assert 'regexp_extract("tenant"."posthog"."events"."elements_chain", \'(?::|")href="(.*?)"\', 1)' in sql
    assert 'array_distinct(regexp_extract_all("tenant"."posthog"."events"."elements_chain"' in sql


@pytest.mark.parametrize(
    "right_column, backing_column",
    [
        ("r.elements_chain_href", "elements_chain"),
        ("r.$session_id", "properties"),
        ("elements_chain_href", "elements_chain"),
        ("$session_id", "properties"),
    ],
)
def test_any_join_keeps_the_backing_column_of_a_lowered_event_field(right_column: str, backing_column: str) -> None:
    database = Database(include_posthog_tables=True)
    assert (trino_database := _context_with_trino_table().database) is not None
    database.tables.add_child(trino_database.tables.children["users"])
    context = HogQLContext(
        database=database,
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        trino_table_locators={"events": ("tenant", "posthog", "events")},
    )

    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT {right_column} FROM users l LEFT ANY JOIN events r ON l.user_id = r.distinct_id"),
        context,
        "trino",
    )

    assert f'"r"."{backing_column}"' in sql
    assert f'"__hogql_any_ranked_0"."{backing_column}"' in sql


def test_uuid_comparison_on_exported_table_compares_as_varchar() -> None:
    context = HogQLContext(
        database=Database(include_posthog_tables=True),
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        trino_table_locators={"events": ("tenant", "posthog", "events")},
    )

    sql, _ = prepare_and_print_ast(parse_select("SELECT 1 FROM events WHERE uuid = toUUID(event)"), context, "trino")

    assert (
        '(CAST("tenant"."posthog"."events"."uuid" AS VARCHAR) = '
        'CAST(CAST("tenant"."posthog"."events"."event" AS UUID) AS VARCHAR))'
    ) in sql


@pytest.mark.parametrize(
    "key, expected_path",
    [
        ("plan", "'$[\"plan\"]'"),
        ("it's", "'$[\"it''s\"]'"),
        ("%(hogql_val_0)s", "'$[\"%(hogql_val_0)s\"]'"),
        ('a"b\\c', '\'$["a\\"b\\\\c"]\''),
    ],
)
def test_grouped_json_property_prints_the_same_path_in_projection_and_group_by(key: str, expected_path: str) -> None:
    context = _context_with_trino_table()
    escaped_key = key.replace("\\", "\\\\").replace("'", "\\'")

    sql, _ = prepare_and_print_ast(
        parse_select(
            f"SELECT JSONExtractString(properties, '{escaped_key}') = '' AS missing, count() FROM users "
            f"GROUP BY JSONExtractString(properties, '{escaped_key}')"
        ),
        context,
        "trino",
    )
    sql, values = convert_pyformat_placeholders(sql, context.values)

    grouped = f'json_extract_scalar("users"."properties", {expected_path})'
    assert sql.count(grouped) == 2
    assert sql.split(" GROUP BY ")[1].count(grouped) == 1
    assert values == []


@pytest.mark.parametrize(
    "expression, group_by, order_by, expected_order, expected_values",
    [
        ("user_id", "account_id", "total", "2 ASC", []),
        (
            "concat(user_id, 'suffix')",
            "concat(user_id, 'suffix')",
            "account_id DESC",
            "1 DESC",
            [],
        ),
        ("properties.color", "account_id", "account_id", "1 ASC", []),
        ("0", "account_id", "account_id", "1 ASC", []),
        ("user_id", "account_id", "2", "2 ASC", []),
        (
            "user_id",
            "account_id",
            "concat(account_id, 'suffix')",
            'concat(CAST("users"."user_id" AS VARCHAR), CAST(\'suffix\' AS VARCHAR)) ASC',
            [],
        ),
    ],
)
def test_lowers_clickhouse_select_alias_references_to_expressions(
    expression: str, group_by: str, order_by: str, expected_order: str, expected_values: list[str]
) -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select(
            f"SELECT {expression} AS account_id, count() AS total FROM users "
            f"GROUP BY {group_by} HAVING total > 0 ORDER BY {order_by}"
        ),
        context,
        "trino",
    )

    assert "GROUP BY 1" in sql
    assert "HAVING (count(*) > 0)" in sql
    sql, values = convert_pyformat_placeholders(sql, context.values)
    assert sql.endswith(f"ORDER BY {expected_order}")
    assert values == expected_values


@pytest.mark.parametrize("depth", [1, 4])
def test_scalar_cte_chains_preserve_results(depth: int) -> None:
    ctes = ["1 AS c0", *[f"c{i - 1} + c{i - 1} AS c{i}" for i in range(1, depth + 1)]]
    sql, _ = prepare_and_print_ast(
        parse_select(f"WITH {', '.join(ctes)} SELECT c{depth}"), _context_with_trino_table(), "trino"
    )
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql).fetchall() == [(2**depth,)]


def test_wide_subquery_scalar_cte_references_stay_within_budget() -> None:
    columns = ", ".join(f"user_id AS c{i}" for i in range(100))
    references = ", ".join("total" for _ in range(100))
    sql, _ = prepare_and_print_ast(
        parse_select(
            f"WITH wide AS (SELECT {columns} FROM users), (SELECT count() FROM wide) AS total SELECT {references}"
        ),
        _context_with_trino_table(),
        "trino",
    )
    assert sql.count('(SELECT count(*) FROM "wide")') == 100


def test_rejects_excessive_scalar_cte_expansion() -> None:
    ctes = ["1 AS c0", *[f"c{i - 1} + c{i - 1} AS c{i}" for i in range(1, 18)]]
    with pytest.raises(TrinoLoweringError, match="TRINO_AST_EXPANSION_LIMIT"):
        prepare_and_print_ast(parse_select(f"WITH {', '.join(ctes)} SELECT c17"), _context_with_trino_table(), "trino")


@pytest.mark.parametrize("length", ["", ", -1"])
def test_nested_array_slices_have_bounded_sql_size(length: str) -> None:
    expression = "[1, 2, 3]"
    for _ in range(4):
        expression = f"arraySlice({expression}, 1{length})"
    sql, _ = prepare_and_print_ast(parse_select(f"SELECT {expression}"), _context_with_trino_table(), "trino")
    assert len(sql) < 10_000
    assert sql.count("ARRAY[1, 2, 3]") == 1


@pytest.mark.parametrize("projection", ["id", "users.id"])
def test_scalar_ctes_do_not_replace_real_columns(projection: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"WITH 1 AS id SELECT {projection} FROM users"), _context_with_trino_table(), "trino"
    )
    assert sql.startswith('SELECT "users"."id" FROM ')


def test_accepts_large_queries_without_expansion() -> None:
    projections = ", ".join(f"id + {i} AS c{i}" for i in range(1_500))
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT {projections} FROM users"), _context_with_trino_table(), "trino"
    )
    assert '"c1499"' in sql


def test_rejects_excessive_select_alias_expansion() -> None:
    projections = ["1 AS a0", *[f"a{i - 1} + a{i - 1} AS a{i}" for i in range(1, 18)]]
    with pytest.raises(TrinoLoweringError, match="TRINO_AST_EXPANSION_LIMIT"):
        prepare_and_print_ast(parse_select(f"SELECT {', '.join(projections)}"), _context_with_trino_table(), "trino")


@pytest.mark.parametrize("seed_alias", ["a0", "id", "ID"])
def test_layers_select_alias_chains_over_a_subquery_instead_of_expanding_them(seed_alias: str) -> None:
    projections = [
        f"id + 1 AS {seed_alias}",
        f"{seed_alias} + {seed_alias} AS a1",
        *[f"a{i - 1} + a{i - 1} AS a{i}" for i in range(2, 18)],
    ]
    sql, _ = prepare_and_print_ast(
        parse_select(f"WITH s AS (SELECT 1 AS id) SELECT {', '.join(projections)} FROM s"),
        _context_with_trino_table(),
        "trino",
    )
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql).fetchall() == [tuple(2**i for i in range(1, 19))]


_LONG_ALIAS_CHAIN = ", ".join(["id AS a0", *[f"a{i - 1} + 1 AS a{i}" for i in range(1, 60)], "a0 + 1 AS z"])
_WIDE_SOURCE = ", ".join(f"1 AS c{i}" for i in range(500))
_ALIAS_LINKS_OVER_WIDE_SOURCE = ", ".join(
    ["c0 AS a0", *[f"a{i - 1} + 1 AS a{i}" for i in range(1, 22)], "a0 + a0 AS z"]
)


@pytest.mark.parametrize(
    "query, expected",
    [
        ("WITH s AS (SELECT 1 AS id, 5 AS A) SELECT id AS a, a + a AS b FROM s", [(1, 2)]),
        (f"WITH s AS (SELECT 1 AS id) SELECT {_LONG_ALIAS_CHAIN} FROM s", [(*range(1, 61), 2)]),
        (f"WITH s AS (SELECT {_WIDE_SOURCE}) SELECT {_ALIAS_LINKS_OVER_WIDE_SOURCE} FROM s", [(*range(1, 23), 2)]),
    ],
)
def test_select_alias_chains_the_layering_skips_keep_their_results(query: str, expected: list[tuple]) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql).fetchall() == expected


def test_layered_select_aliases_keep_view_columns_the_view_star_omits() -> None:
    context = _context_with_trino_table()
    assert context.database is not None
    context.database.tables.add_child(
        TableNode(
            name="v",
            table=SavedQuery(
                id="v",
                name="v",
                query="SELECT 7 AS secret, 1 AS id",
                fields={
                    "secret": IntegerDatabaseField(name="secret", hidden=True),
                    "id": IntegerDatabaseField(name="id"),
                },
            ),
        )
    )
    sql, _ = prepare_and_print_ast(parse_select("SELECT secret, id AS a, a + a AS b FROM v"), context, "trino")
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql).fetchall() == [(7, 1, 2)]


@pytest.mark.parametrize(
    "date_alias",
    [
        "toMonday(toDate('2026-11-27'))",
        "toLastDayOfMonth(toDate('2026-11-27'))",
        "(SELECT max(d) FROM (SELECT toDate('2026-11-27') AS d))",
    ],
)
def test_layered_select_aliases_keep_the_date_type_the_printer_inferred(date_alias: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"WITH s AS (SELECT 1 AS id) SELECT {date_alias} AS a, a + 1 AS b, a + 2 AS c FROM s"),
        _context_with_trino_table(),
        "trino",
    )
    assert sql.count("date_add('day'") == 2


@pytest.mark.parametrize(
    "query, expected",
    [
        (
            "SELECT id AS a, a + a AS b FROM (SELECT 1 AS id, 2 AS unused, 3 AS UNUSED) AS src",
            'SELECT "src"."id" AS "a", ("src"."id" + "src"."id") AS "b" FROM',
        ),
        (
            "WITH seed AS (SELECT 1 AS id) SELECT id AS a, arrayMap(a -> a + a, [2]) AS b FROM seed AS src",
            'transform(ARRAY[2], "a" -> ("a" + "a"))',
        ),
        (
            "WITH s AS (SELECT 1 AS id) SELECT id AS a, arrayMap(x -> a + a, [2]) AS b FROM s",
            'transform(ARRAY[2], "x" -> ("s"."id" + "s"."id"))',
        ),
        (
            "WITH s AS (SELECT properties FROM users) "
            "SELECT properties.flag AS a, coalesce(a, true) AS b, coalesce(a, false) AS c FROM s",
            'coalesce(CAST(json_extract_scalar("s"."properties", \'$["flag"]\') AS BOOLEAN), true)',
        ),
        (
            "SELECT other AS properties, length(properties) AS a, length(properties) AS b, "
            "concat(properties.flag, '!') AS c FROM (SELECT properties, properties AS other FROM users) AS s",
            'concat(CAST(json_extract_scalar("s"."other", \'$["flag"]\') AS VARCHAR)',
        ),
        (
            "SELECT other AS properties, length(properties) AS a, length(properties) AS b "
            "FROM (SELECT properties, properties AS other FROM users) AS s WHERE properties.flag = 'x'",
            'WHERE (json_extract_scalar("s"."other", \'$["flag"]\') = \'x\')',
        ),
    ],
)
def test_does_not_layer_select_alias_reads_inside_lambdas_or_over_properties(query: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")
    assert expected in sql


def test_rejects_excessive_rendered_expression_size() -> None:
    expression = "user_id"
    for _ in range(6):
        expression = f"replaceOne({expression}, 'a', 'b')"
    with (
        mock.patch("posthog.hogql.printer.trino.MAX_TRINO_SQL_LENGTH", 10_000),
        pytest.raises(TrinoLoweringError, match="TRINO_SQL_SIZE_LIMIT"),
    ):
        prepare_and_print_ast(parse_select(f"SELECT {expression} FROM users"), _context_with_trino_table(), "trino")


@pytest.mark.parametrize("count", [10_001, 20_000])
def test_rejects_numbers_above_the_trino_sequence_limit(count: int) -> None:
    with pytest.raises(TrinoLoweringError, match="TRINO_NUMBERS_ROW_LIMIT_EXCEEDED"):
        prepare_and_print_ast(
            parse_select(f"SELECT number FROM numbers({count})"), _context_with_trino_table(), "trino"
        )


@pytest.mark.parametrize("name", ["date", "Date", "DATE"])
@pytest.mark.parametrize("dialect", ["clickhouse", "hogql", "trino"])
def test_date_alias_is_case_insensitive(name: str, dialect: HogQLDialect) -> None:
    context = _context_with_trino_table()
    context.team_id = 1
    query = resolve_types(parse_select(f"SELECT {name}('2026-01-01') AS day"), context, dialect)
    if dialect != "trino":
        with pytest.raises(QueryError, match="Unsupported function call"):
            print_prepared_ast(query, context, dialect)
        return
    sql = print_prepared_ast(query, context, dialect)
    expected_context = _context_with_trino_table()
    expected_context.team_id = 1
    expected = print_prepared_ast(
        resolve_types(parse_select("SELECT toDate('2026-01-01') AS day"), expected_context, dialect),
        expected_context,
        dialect,
    )
    assert sql
    assert sql == expected


def test_inlines_scalar_ctes_for_trino() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("WITH '2025-01-01' AS cutoff SELECT user_id FROM users WHERE created_at >= toDateTime(cutoff)"),
        _context_with_trino_table(),
        "trino",
    )

    assert "WITH" not in sql
    assert '"users"."created_at" >= CAST(\'2025-01-01\' AS TIMESTAMP)' in sql


def test_lowers_dynamic_numbers_with_a_bounded_cardinality() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT number FROM numbers(dateDiff('day', toDate('2025-01-01'), today()))"),
        _context_with_trino_table(),
        "trino",
    )

    assert "least(greatest(" in sql
    assert "10000" in sql


@pytest.mark.parametrize(
    "expression, expected",
    [
        (
            "''",
            "('' IS NULL OR '' = ''), ('' IS NOT NULL AND '' <> '')",
        ),
        ("[]", "(ARRAY[] IS NULL OR cardinality(ARRAY[]) = 0), (ARRAY[] IS NOT NULL AND cardinality(ARRAY[]) > 0)"),
        (
            "[1]",
            "(ARRAY[1] IS NULL OR cardinality(ARRAY[1]) = 0), (ARRAY[1] IS NOT NULL AND cardinality(ARRAY[1]) > 0)",
        ),
        (
            "mapFromArrays([], [])",
            "(map(ARRAY[], ARRAY[]) IS NULL OR cardinality(map(ARRAY[], ARRAY[])) = 0), "
            "(map(ARRAY[], ARRAY[]) IS NOT NULL AND cardinality(map(ARRAY[], ARRAY[])) > 0)",
        ),
        (
            "mapFromArrays([1], [2])",
            "(map(ARRAY[1], ARRAY[2]) IS NULL OR cardinality(map(ARRAY[1], ARRAY[2])) = 0), "
            "(map(ARRAY[1], ARRAY[2]) IS NOT NULL AND cardinality(map(ARRAY[1], ARRAY[2])) > 0)",
        ),
    ],
)
def test_prints_empty_according_to_resolved_argument_type(expression: str, expected: str) -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT empty({expression}), notEmpty({expression})"), context, "trino"
    )

    assert sql == f"SELECT {expected}"


@pytest.mark.parametrize("value, expected_empty", [("", True), ("hello", False), (None, True)])
def test_empty_string_predicates_return_expected_results(value: str | None, expected_empty: bool) -> None:
    context = HogQLContext()
    argument = ast.Constant(value=value, type=ast.StringType(nullable=True))
    empty_sql = print_prepared_ast(ast.Call(name="empty", args=[argument]), context, "trino")
    not_empty_sql = print_prepared_ast(ast.Call(name="notEmpty", args=[argument]), context, "trino")
    sql, values = convert_pyformat_placeholders(f"SELECT {empty_sql}, {not_empty_sql}", context.values)

    with closing(sqlite3.connect(":memory:")) as connection:
        assert connection.execute(sql, values).fetchone() == (expected_empty, not expected_empty)


def test_rejects_empty_for_unsupported_types_with_stable_error() -> None:
    context = _context_with_trino_table()

    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(parse_select("SELECT notEmpty(1)"), context, "trino")

    assert error.value.feature_code == "TRINO_EMPTY_ARGUMENT_TYPE_UNSUPPORTED"


def test_prints_empty_for_lowered_json_property_after_second_resolution() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT notEmpty(properties.task_run_id) FROM users"),
        context,
        "trino",
    )

    assert 'json_extract_scalar("users"."properties", \'$["task_run_id"]\') <> \'\'' in sql
    assert context.values == {}


@pytest.mark.parametrize(
    "expression", ["coalesce(properties.task_run_id, '')", "ifNull(properties.task_run_id, user_id)"]
)
def test_prints_not_empty_for_a_property_read_with_a_string_fallback(expression: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT notEmpty({expression}) FROM users"), _context_with_trino_table(), "trino"
    )

    assert sql.startswith('SELECT (coalesce(json_extract_scalar("users"."properties", \'$["task_run_id"]\'), ')
    assert " IS NOT NULL AND coalesce(" in sql


def test_lowers_nested_json_keys_and_values_raw() -> None:
    context = _context_with_trino_table()
    sql, _ = prepare_and_print_ast(parse_select("SELECT JSONExtractKeysAndValuesRaw('{}', 'teams')"), context, "trino")

    assert "map_entries(CAST(json_extract(" in sql
    assert context.values == {}
    assert "'$[\"teams\"]'" in sql


def test_lowers_currency_conversion_with_the_trino_exchange_rate_table() -> None:
    context = _context_with_trino_table()
    context.trino_table_locators = {
        **context.trino_table_locators,
        "exchange_rate": ("ducklake", "posthog", "exchange_rate"),
    }

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT convertCurrency(user_id, 'USD', 100, DATE(created_at)) FROM users"),
        context,
        "trino",
    )

    assert "max_by(CAST(__hogql_from_rate.rate AS DECIMAL(38, 10)), __hogql_from_rate.date)" in sql
    assert 'FROM "ducklake"."posthog"."exchange_rate" AS __hogql_from_rate' in sql
    assert '__hogql_from_rate.date <= CAST(CAST("users"."created_at" AS DATE) AS DATE)' in sql
    assert "NULLIF" in sql


def test_rejects_currency_conversion_without_an_exchange_rate_locator() -> None:
    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(
            parse_select("SELECT convertCurrency(user_id, 'USD', 100) FROM users"),
            _context_with_trino_table(),
            "trino",
        )

    assert error.value.feature_code == "TRINO_EXCHANGE_RATE_TABLE_REQUIRED"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("numbers(3)", "ROW(CAST(0 AS BIGINT), CAST(greatest((3) - 1, 0) AS BIGINT))"),
        ("numbers(4, 2)", "ROW(CAST(4 AS BIGINT), CAST(greatest((6) - 1, 4) AS BIGINT))"),
        ("numbers(0)", "ROW(CAST(0 AS BIGINT), CAST(greatest((0) - 1, 0) AS BIGINT))"),
    ],
)
def test_lowers_numbers_to_bounded_unnest(source: str, expected: str) -> None:
    context = HogQLContext(
        database=Database(include_posthog_tables=True),
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        limit_top_select=False,
        restricted_properties=set(),
    )

    sql, _ = prepare_and_print_ast(parse_select(f"SELECT number FROM {source}"), context, "trino")

    assert f"FROM UNNEST(filter(element_at(transform(ARRAY[{expected}" in sql
    assert 'AS "numbers" ("number")' in sql


def test_bounds_dynamic_numbers_input() -> None:
    context = HogQLContext(
        database=Database(include_posthog_tables=True),
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        limit_top_select=False,
        restricted_properties=set(),
    )

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT number FROM numbers(dateDiff('day', toDate('2025-01-01'), today()))"),
        context,
        "trino",
    )

    assert "least(greatest(" in sql
    assert "10000" in sql
    assert sql.count("date_diff(") == 1


def test_lowers_single_array_join_to_cross_join_unnest() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT item FROM users ARRAY JOIN [1, 2] AS item"),
        context,
        "trino",
    )

    assert (
        'CROSS JOIN UNNEST(transform(ARRAY[1, 2], "__trino_unnest_0_value" -> ROW("__trino_unnest_0_value"))) '
        'AS "__trino_unnest_0" ("item")'
        in sql
        and 'SELECT "__trino_unnest_0"."item"' in sql
    )


def test_internal_unnest_function_is_not_shadowed_by_a_cte() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select("WITH __trino_unnest AS (SELECT 1 AS value) SELECT arrayJoin([1, 2]) AS item"),
        context,
        "trino",
    )

    assert "FROM UNNEST(transform(ARRAY[1, 2]" in sql
    assert 'AS "__trino_array_function_0" ("value_0")' in sql


def test_lowers_multi_array_join_with_equal_cardinality_guard() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT first, second FROM users "
            "ARRAY JOIN splitByChar(',', user_id) AS first, splitByChar(',', user_id) AS second"
        ),
        context,
        "trino",
    )

    assert "CROSS JOIN UNNEST(IF(cardinality(split(" in sql
    assert "= cardinality(split(" in sql
    assert 'AS "__trino_unnest_0" ("first", "second")' in sql


def test_lowers_array_join_function_to_cross_join_unnest() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT arrayJoin([1, 2]) AS item FROM users"),
        context,
        "trino",
    )

    assert 'SELECT "__trino_array_function_0"."value_0" AS "item"' in sql
    assert (
        'CROSS JOIN UNNEST(transform(ARRAY[1, 2], "__trino_array_function_0_value" -> '
        'ROW("__trino_array_function_0_value"))) AS "__trino_array_function_0" ("value_0")' in sql
    )


def test_unnests_an_array_of_aggregates_after_grouping() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT user_id, arrayJoin([('rows', count()), ('ids', count(DISTINCT id))]) AS metric, metric.2 AS value "
            "FROM users GROUP BY user_id ORDER BY user_id, metric.1 LIMIT 3"
        ),
        _context_with_trino_table(),
        "trino",
    )

    assert sql.index("GROUP BY") < sql.index("CROSS JOIN UNNEST") < sql.index("ORDER BY") < sql.index("LIMIT 3")


@pytest.mark.parametrize(
    "query, expected",
    [
        (
            "SELECT 7 AS n, arrayJoin([count(), count() + 1]) AS m, arrayMap(n -> n + m, [1, 2]) AS vals FROM users",
            '"n" -> ("n" + "__trino_array_function_0"."value_0")',
        ),
        (
            "SELECT (WITH t AS (SELECT 1 AS k) SELECT k FROM t) AS x, arrayJoin([count()]) AS n FROM users",
            '(WITH "t" AS (SELECT 1 AS "k") SELECT "t"."k" FROM "t") AS "x"',
        ),
    ],
)
def test_unnests_an_array_of_aggregates_next_to_other_projections(query: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")

    assert expected in sql


def test_lowers_select_alias_inside_array_join_function() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT [user_id] AS ids, arrayJoin(ids) AS item FROM users"),
        _context_with_trino_table(),
        "trino",
    )

    assert 'UNNEST(transform(ARRAY["users"."user_id"]' in sql
    assert 'UNNEST(transform("ids"' not in sql


def test_rejects_unverified_funnel_aggregation() -> None:
    with pytest.raises(TrinoLoweringError, match="TRINO_FUNCTION_UNSUPPORTED"):
        prepare_and_print_ast(
            parse_select(
                "SELECT groupArray(tuple(1, 2, user_id, '', [1, 2])) AS events_array, "
                "arrayJoin(aggregate_funnel_trends(1, 2, 2, 10, 'first_touch', 'ordered', [''], events_array)) "
                "AS funnel_result FROM users"
            ),
            _context_with_trino_table(),
            "trino",
        )


def test_lowers_limit_by_to_row_number_wrapper() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT user_id, created_at FROM users ORDER BY created_at DESC LIMIT 2 BY user_id LIMIT 5"),
        context,
        "trino",
    )

    assert 'row_number() OVER (PARTITION BY "users"."user_id" ORDER BY "users"."created_at" DESC)' in sql
    assert 'WHERE ("__hogql_trino_source_0"."__hogql_limit_by_row_0" <= 2)' in sql
    assert 'ORDER BY "__hogql_trino_source_0"."created_at" DESC LIMIT 5' in sql
    assert "LIMIT 2 BY" not in sql


@pytest.mark.parametrize("query", ["SELECT account_id FROM latest", "SELECT * FROM latest"])
def test_lowers_limit_by_inside_a_saved_view(query: str) -> None:
    context = _context_with_trino_table()
    assert context.database is not None
    context.database.tables.add_child(
        TableNode(
            name="latest",
            table=SavedQuery(
                id="latest",
                name="latest",
                query="SELECT user_id AS account_id FROM users ORDER BY created_at DESC LIMIT 1 BY user_id",
                fields={"account_id": StringDatabaseField(name="account_id")},
            ),
        )
    )

    sql, _ = prepare_and_print_ast(parse_select(query), context, "trino")

    assert 'WHERE ("__hogql_trino_source_0"."__hogql_limit_by_row_0" <= 1)' in sql
    assert sql.startswith('SELECT "latest"."account_id" FROM (SELECT "__hogql_trino_source_0"."account_id" FROM')


def test_lowers_qualify_alias_to_outer_filter() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT user_id, row_number() OVER (PARTITION BY user_id ORDER BY created_at DESC) AS position "
            "FROM users QUALIFY position = 1"
        ),
        context,
        "trino",
    )

    assert 'AS "position" FROM "ducklake"."analytics"."users"' in sql
    assert 'WHERE ("__hogql_trino_source_0"."position" = 1)' in sql
    assert "QUALIFY" not in sql


@pytest.mark.parametrize(
    "query",
    [
        "SELECT user_id FROM users QUALIFY row_number() OVER (ORDER BY created_at) = 1",
        "SELECT user_id, row_number() OVER (ORDER BY created_at) AS rn FROM users QUALIFY rn = 1 AND id > 0",
        "SELECT user_id FROM users QUALIFY row_number() OVER (ORDER BY created_at) > 0 ORDER BY id LIMIT 1 BY user_id",
        "SELECT user_id, row_number() OVER (ORDER BY created_at) AS rn FROM users QUALIFY rn > 1 LIMIT 2 BY user_id LIMIT 3",
        "SELECT user_id FROM users ORDER BY row_number() OVER (ORDER BY created_at) LIMIT 1 BY user_id",
        "SELECT user_id, row_number() OVER (ORDER BY created_at) AS rn FROM users ORDER BY 2 LIMIT 1 BY user_id",
        "SELECT user_id, row_number() OVER (ORDER BY created_at) AS rn FROM users LIMIT 1 BY rn",
    ],
)
def test_lowers_staged_window_filters(query: str) -> None:
    sql, node = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")
    assert "QUALIFY" not in sql
    assert "row_number() OVER" in sql
    assert isinstance(node, ast.SelectQuery)
    assert node.limit_by is None
    original = parse_select(query)
    assert isinstance(original, ast.SelectQuery)
    assert len(node.select) == len(original.select)


@pytest.mark.parametrize(
    "operator",
    [
        "UNION ALL",
        "UNION DISTINCT",
        "INTERSECT",
        "INTERSECT ALL",
        "INTERSECT DISTINCT",
        "EXCEPT",
        "EXCEPT ALL",
    ],
)
def test_lowers_named_set_operations(operator: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(
            f"SELECT 1 AS first, 2 AS second FROM users {operator} BY NAME SELECT 2 AS second, 1 AS first FROM users"
        ),
        _context_with_trino_table(),
        "trino",
    )
    assert "BY NAME" not in sql
    assert sql.count('1 AS "first", 2 AS "second"') == 2


def test_folds_constant_row_counts() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT user_id FROM users LIMIT (2 + 3) * 2 OFFSET 3 - 1"),
        _context_with_trino_table(),
        "trino",
    )
    assert sql.endswith("OFFSET 2 ROWS LIMIT 10")
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT user_id FROM users LIMIT 1 + 1 BY user_id"),
        _context_with_trino_table(),
        "trino",
    )
    assert "<= 2)" in sql


@pytest.mark.parametrize("join", ["LEFT SEMI JOIN", "LEFT ANTI JOIN", "SEMI JOIN", "ANTI JOIN"])
def test_lowers_filter_joins(join: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT users.user_id FROM users {join} users AS other ON users.user_id = other.user_id"),
        _context_with_trino_table(),
        "trino",
    )
    assert "SEMI" not in sql
    assert "ANTI" not in sql
    assert 'SELECT DISTINCT "other"."user_id"' in sql
    if "ANTI" in join:
        assert '"other"."__hogql_filter_join_match" IS NULL' in sql


@pytest.mark.parametrize("join", ["RIGHT ANY JOIN", "RIGHT SEMI JOIN", "RIGHT ANTI JOIN"])
@pytest.mark.parametrize("position", [1, 2])
def test_rejects_right_modes_in_join_chains(join: str, position: int) -> None:
    joins = ["INNER JOIN", "INNER JOIN"]
    joins[position - 1] = join
    query = (
        f"SELECT third.user_id FROM users {joins[0]} users AS other ON users.user_id = other.user_id "
        f"{joins[1]} users AS third ON other.user_id = third.user_id"
    )
    with pytest.raises(TrinoLoweringError, match="TRINO_RIGHT_JOIN_CHAIN_UNSUPPORTED"):
        prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")


@pytest.mark.parametrize("join", ["RIGHT ANY JOIN", "RIGHT SEMI JOIN", "RIGHT ANTI JOIN"])
def test_lowers_right_join_by_reversing_inputs(join: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT other.user_id FROM users {join} users AS other ON users.user_id = other.user_id"),
        _context_with_trino_table(),
        "trino",
    )
    assert "RIGHT" not in sql
    assert "ANY" not in sql
    assert "SEMI" not in sql
    assert "ANTI" not in sql


@pytest.mark.parametrize(
    ("join", "comparison", "expected"),
    [
        ("LEFT ASOF JOIN", "lhs.ts >= rhs.ts", [(1, 0), (5, 40), (5, 40), (7, 0)]),
        ("LEFT ASOF JOIN", "rhs.ts <= lhs.ts", [(1, 0), (5, 40), (5, 40), (7, 0)]),
        ("LEFT ASOF JOIN", "lhs.ts <= rhs.ts", [(1, 20), (5, 60), (5, 60), (7, 0)]),
        ("LEFT ASOF JOIN", "rhs.ts >= lhs.ts", [(1, 20), (5, 60), (5, 60), (7, 0)]),
        ("ASOF INNER JOIN", "lhs.ts >= rhs.ts", [(5, 40), (5, 40)]),
    ],
)
def test_asof_rewrite_preserves_duplicate_left_rows(
    join: str, comparison: str, expected: list[tuple[int, int | None]]
) -> None:
    query = (
        "WITH left_rows AS (SELECT 1 AS key, 5 AS ts UNION ALL SELECT 1, 5 UNION ALL SELECT 3, 7 UNION ALL SELECT 1, 1), "
        "right_rows AS (SELECT 1 AS key, 2 AS ts, 20 AS amount UNION ALL SELECT 1, 4, 40 UNION ALL SELECT 1, 4, 40 "
        "UNION ALL SELECT 1, 6, 60 UNION ALL SELECT 1, 6, 60) "
        f"SELECT lhs.ts, rhs.amount FROM left_rows lhs {join} right_rows rhs "
        f"ON lhs.key = rhs.key AND {comparison} ORDER BY lhs.ts"
    )
    context = _context_with_trino_table()
    sql, node = prepare_and_print_ast(parse_select(query), context, "trino")
    assert "ASOF" not in sql
    assert "row_number() OVER (PARTITION BY" in sql
    assert "row_number() OVER ()" not in sql
    assert isinstance(node, ast.SelectQuery)
    assert node.type is not None
    assert list(node.type.columns) == ["ts", "amount"]
    sql, values = convert_pyformat_placeholders(sql, context.values)
    with duckdb.connect(":memory:", config={"threads": 1}) as connection:
        assert connection.execute(sql, values).fetchall() == expected


@pytest.mark.parametrize("array", ["[1, 2]", "['a', 'b']", "[true, false]", "[NULL, 1]"])
def test_lowers_left_array_join_with_typed_default(array: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT item FROM users LEFT ARRAY JOIN {array} AS item"),
        _context_with_trino_table(),
        "trino",
    )
    assert "LEFT ARRAY JOIN" not in sql
    assert "CROSS JOIN UNNEST(CASE WHEN" in sql
    assert "cardinality(" in sql


@pytest.mark.parametrize("include_nulls", [False, True])
def test_lowers_unpivot_to_single_scan(include_nulls: bool) -> None:
    modifier = " INCLUDE NULLS" if include_nulls else ""
    sql, node = prepare_and_print_ast(
        parse_select(f"SELECT * FROM users UNPIVOT{modifier}(value FOR key IN (user_id))"),
        _context_with_trino_table(),
        "trino",
    )
    assert "UNPIVOT" not in sql
    assert sql.count('"ducklake"."analytics"."users"') == 1
    assert "CROSS JOIN UNNEST(ARRAY[ROW(" in sql
    assert ("IS NOT NULL" in sql) is not include_nulls
    assert isinstance(node, ast.SelectQuery)
    assert node.type is not None
    assert "user_id" not in node.type.columns
    assert {"value", "key"} <= node.type.columns.keys()


@pytest.mark.parametrize(
    ("query", "code"),
    [
        (
            "SELECT other.id FROM users LEFT SEMI JOIN users other ON users.id = other.id",
            "TRINO_FILTER_JOIN_RIGHT_OUTPUT_UNSUPPORTED",
        ),
        (
            "SELECT users.id FROM users RIGHT ANY JOIN users other ON users.id = other.id JOIN users third ON users.id = third.id",
            "TRINO_RIGHT_JOIN_CHAIN_UNSUPPORTED",
        ),
        (
            "SELECT users.id FROM users LEFT ASOF JOIN users other ON users.id = other.id",
            "TRINO_ASOF_CONSTRAINT_UNSUPPORTED",
        ),
        (
            "SELECT users.id FROM users LEFT ASOF JOIN users other ON users.id = other.id AND users.created_at >= other.created_at AND users.id > other.id",
            "TRINO_ASOF_CONSTRAINT_UNSUPPORTED",
        ),
        ("SELECT * FROM users PIVOT(sum(id) FOR user_id IN ('a', 'a'))", "TRINO_PIVOT_OUTPUT_COLLISION"),
        ("SELECT * FROM users UNPIVOT(value FOR key IN (id, user_id))", "TRINO_UNPIVOT_TYPE_UNSUPPORTED"),
        (
            "SELECT l.properties.plan FROM users l LEFT ASOF JOIN users r "
            "ON l.id = r.id AND l.created_at >= r.created_at",
            "TRINO_ASOF_OUTPUT_UNSUPPORTED",
        ),
        (
            "SELECT user_id FROM users QUALIFY row_number() OVER (ORDER BY id) > 0 ORDER BY id WITH FILL LIMIT 1 BY user_id",
            "TRINO_WITH_FILL_UNSUPPORTED",
        ),
    ],
)
def test_relational_rewrites_reject_unsafe_shapes(query: str, code: str) -> None:
    with pytest.raises(TrinoLoweringError, match=code):
        prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")


def test_internal_array_join_without_from() -> None:
    query = parse_select("SELECT 1")
    assert isinstance(query, ast.SelectQuery)
    query.select = [ast.Field(chain=["item"])]
    query.array_join_op = "LEFT ARRAY JOIN"
    query.array_join_list = [ast.Alias(alias="item", expr=parse_expr("arrayFilter(value -> false, [1])"))]
    sql, _ = prepare_and_print_ast(query, _context_with_trino_table(), "trino")
    assert "FROM UNNEST(" in sql
    assert "ROW(0)" in sql


def test_qualify_uses_the_resolved_field_not_a_matching_output_name() -> None:
    query = (
        "WITH rows AS (SELECT 1 AS id UNION ALL SELECT 2) "
        "SELECT lhs.id, row_number() OVER (ORDER BY lhs.id) AS rn FROM rows lhs "
        "JOIN rows rhs ON lhs.id + 1 = rhs.id QUALIFY rhs.id = 2"
    )
    context = _context_with_trino_table()
    sql, _ = prepare_and_print_ast(parse_select(query), context, "trino")
    sql, values = convert_pyformat_placeholders(sql, context.values)
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql, values).fetchall() == [(1, 1)]


@pytest.mark.parametrize("aggregate", ["count()", "sum(id)", "avg(id)", "min(id)", "max(id)"])
@pytest.mark.parametrize("group_by", ["", " GROUP BY created_at"])
def test_lowers_static_pivot(aggregate: str, group_by: str) -> None:
    context = _context_with_trino_table()
    sql, node = prepare_and_print_ast(
        parse_select(
            f"SELECT * FROM (SELECT user_id, id, created_at FROM users) "
            f"PIVOT({aggregate} FOR user_id IN ('a', 'b'){group_by})"
        ),
        context,
        "trino",
    )
    assert "PIVOT" not in sql
    assert sql.count("FILTER (WHERE") == 2
    assert 'AS "a"' in sql
    assert 'AS "b"' in sql
    assert isinstance(node, ast.SelectQuery)
    assert node.type is not None
    assert "user_id" not in node.type.columns


@pytest.mark.parametrize(
    "percentage, offset, expected",
    [
        (50, 0, [(1,), (2,), (3,)]),
        (50, 1, [(2,), (3,), (4,)]),
        (1, 0, [(1,)]),
        (0, 0, []),
        (100, 0, [(1,), (2,), (3,), (4,), (5,)]),
    ],
)
@pytest.mark.parametrize("order_by", ["id", "1"])
def test_percentage_limit_rounds_up(percentage: int, offset: int, expected: list[tuple[int]], order_by: str) -> None:
    context = _context_with_trino_table()
    query = parse_select(
        f"WITH rows AS (SELECT 3 AS id UNION ALL SELECT 1 UNION ALL SELECT 5 UNION ALL SELECT 2 UNION ALL SELECT 4) "
        f"SELECT id FROM rows ORDER BY {order_by} LIMIT {percentage} OFFSET {offset}"
    )
    assert isinstance(query, ast.SelectQuery)
    query.limit_percent = True
    sql, _ = prepare_and_print_ast(query, context, "trino")
    sql, values = convert_pyformat_placeholders(sql, context.values)
    assert "PERCENT" not in sql
    assert "OVER (ORDER BY 1" not in sql
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql, values).fetchall() == expected


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            "WITH rows AS (SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'a' UNION ALL SELECT 3, 'b') "
            "SELECT name FROM rows QUALIFY row_number() OVER (ORDER BY id) > 1 ORDER BY id DESC LIMIT 1 BY name",
            [("b",), ("a",)],
        ),
        (
            "WITH rows AS (SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'a' UNION ALL SELECT 3, 'b') "
            "SELECT name FROM rows ORDER BY row_number() OVER (ORDER BY id DESC) LIMIT 1 BY name",
            [("b",), ("a",)],
        ),
        (
            "WITH rows AS (SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'a' UNION ALL SELECT 3, 'b') "
            "SELECT DISTINCT name FROM rows QUALIFY row_number() OVER (ORDER BY id) > 0 ORDER BY name",
            [("a",), ("b",)],
        ),
        (
            "WITH left_rows AS (SELECT 1 AS id UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT NULL), "
            "right_rows AS (SELECT 1 AS id UNION ALL SELECT 1 UNION ALL SELECT NULL) "
            "SELECT lhs.id FROM left_rows lhs LEFT SEMI JOIN right_rows rhs ON lhs.id = rhs.id",
            [(1,), (1,)],
        ),
        (
            "WITH left_rows AS (SELECT 1 AS id UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT NULL), "
            "right_rows AS (SELECT 1 AS id UNION ALL SELECT 1 UNION ALL SELECT NULL) "
            "SELECT lhs.id FROM left_rows lhs LEFT ANTI JOIN right_rows rhs ON lhs.id = rhs.id",
            [(2,), (None,)],
        ),
        (
            "SELECT 1 AS first, 2 AS second UNION ALL BY NAME SELECT 2 AS second, 1 AS first",
            [(1, 2), (1, 2)],
        ),
        (
            "WITH rows AS (SELECT 3 AS id, 'a' AS name UNION ALL SELECT 1, 'b' UNION ALL SELECT 3, 'a' "
            "UNION ALL SELECT 2, 'c') SELECT DISTINCT name AS label FROM rows ORDER BY id DESC LIMIT 2",
            [("a",), ("c",)],
        ),
        (
            "WITH rows AS (SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'a' UNION ALL SELECT 3, 'b') "
            "SELECT DISTINCT name, row_number() OVER (ORDER BY id) AS position FROM rows QUALIFY position > 1 "
            "ORDER BY id DESC",
            [("b", 3), ("a", 2)],
        ),
        (
            "WITH rows AS (SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'a') "
            "SELECT DISTINCT 0, name FROM rows ORDER BY name",
            [(0, "a")],
        ),
        (
            "WITH rows AS (SELECT 3 AS id UNION ALL SELECT 1 UNION ALL SELECT 2), "
            "kept AS (SELECT id FROM rows ORDER BY id DESC LIMIT 9999999999 OFFSET 1) "
            "SELECT count(), min(id) FROM kept",
            [(2, 1)],
        ),
        (
            "WITH l AS (SELECT 1 AS k UNION ALL SELECT 2), "
            "r AS (SELECT 1 AS k, 10 AS v, 1 AS live UNION ALL SELECT 1, 20, 2 UNION ALL SELECT 2, 30, 0) "
            "SELECT l.k, count(r.v) AS matches FROM l LEFT ANY JOIN r ON l.k = r.k AND r.live "
            "GROUP BY l.k ORDER BY l.k",
            [(1, 1), (2, 1)],
        ),
        (
            "WITH l AS (SELECT 1 AS k UNION ALL SELECT 2 UNION ALL SELECT 3), "
            "r AS (SELECT 1 AS k, 1 AS live UNION ALL SELECT 2, 0) "
            "SELECT l.k FROM l LEFT SEMI JOIN r ON l.k = r.k AND r.live = 1 ORDER BY l.k",
            [(1,)],
        ),
        (
            "WITH l AS (SELECT 1 AS k UNION ALL SELECT 2 UNION ALL SELECT 3), "
            "r AS (SELECT 1 AS k, 1 AS live UNION ALL SELECT 2, 0) "
            "SELECT l.k FROM l LEFT ANTI JOIN r ON l.k = r.k AND r.live = 1 ORDER BY l.k",
            [(2,), (3,)],
        ),
        # ANY JOIN ON terms that read one side only filter the match; they don't need to be equality keys.
        (
            "WITH l AS (SELECT 1 AS k UNION ALL SELECT 2 UNION ALL SELECT 3) "
            "SELECT l.k, r.v FROM l LEFT ANY JOIN right_view AS r ON l.k = r.k AND r.live > 0 ORDER BY l.k",
            [(1, 20), (2, 30), (3, 0)],
        ),
        (
            "WITH l AS (SELECT 1 AS k UNION ALL SELECT 2) "
            "SELECT l.k, r.v FROM l LEFT ANY JOIN right_view AS r ON equals(l.k, r.k) AND l.k > 1 ORDER BY l.k",
            [(1, 0), (2, 30)],
        ),
        (
            "SELECT l.k, r.v, r.s, r.n FROM (SELECT 1 AS k UNION ALL SELECT 2) AS l "
            "LEFT JOIN (SELECT 2 AS k, 5 AS v, 'x' AS s, if(1 = 1, NULL, 1) AS n) AS r ON l.k = r.k ORDER BY l.k",
            [(1, 0, "", None), (2, 5, "x", None)],
        ),
        (
            "SELECT l.k, r.v FROM (SELECT 1 AS k) AS l RIGHT JOIN (SELECT 2 AS k, 5 AS v) AS r ON l.k = r.k",
            [(0, 5)],
        ),
        (
            "SELECT l.k, r.v FROM (SELECT 1 AS k) AS l FULL JOIN (SELECT 2 AS k, 5 AS v) AS r ON l.k = r.k "
            "ORDER BY l.k, r.v",
            [(0, 5), (1, 0)],
        ),
        (
            "SELECT l.k, c.w FROM (SELECT 1 AS k) AS l LEFT JOIN (SELECT 2 AS k, 3 AS v) AS r ON l.k = r.k "
            "JOIN (SELECT 0 AS v, 9 AS w) AS c ON r.v = c.v",
            [(1, 9)],
        ),
        (
            "SELECT q.v FROM (SELECT r.v FROM (SELECT 1 AS k) AS l "
            "LEFT JOIN (SELECT 2 AS k, 3 AS v) AS r ON l.k = r.k) AS q",
            [(0,)],
        ),
        (
            "SELECT l.k FROM (SELECT 1 AS k UNION ALL SELECT 2) AS l "
            "LEFT JOIN (SELECT 2 AS k, 'F' AS s) AS r ON l.k = r.k WHERE r.s = ''",
            [(1,)],
        ),
        (
            "SELECT r.d FROM (SELECT 2 AS k) AS l LEFT JOIN (SELECT 2 AS k, "
            "CAST('2024-01-02' AS DateTime) - CAST('2024-01-01' AS DateTime) AS d) AS r ON l.k = r.k",
            [(datetime.timedelta(days=1),)],
        ),
        (
            "SELECT r.d FROM (SELECT 2 AS k) AS l LEFT JOIN (SELECT 7, 2 AS k, "
            "CAST('2024-01-02' AS DateTime) - CAST('2024-01-01' AS DateTime) AS d) AS r ON l.k = r.k",
            [(datetime.timedelta(days=1),)],
        ),
        (
            "WITH r AS (SELECT 2 AS k, CAST('2024-01-02' AS DateTime) - CAST('2024-01-01' AS DateTime) AS d) "
            "SELECT r.d FROM (SELECT 2 AS k) AS l LEFT JOIN r ON l.k = r.k",
            [(datetime.timedelta(days=1),)],
        ),
        (
            "SELECT l.k FROM (SELECT 1 AS k) AS l LEFT JOIN (SELECT 2 AS k, 5 AS v) AS r ON l.k = r.k WHERE r.v = '0'",
            [(1,)],
        ),
        (
            "WITH l AS (SELECT 1 AS k, 1 AS live UNION ALL SELECT 1, 0) "
            "SELECT l.live, r.v FROM l ANY INNER JOIN right_view AS r ON and(equals(l.k, r.k), equals(l.live, r.live)) "
            "ORDER BY l.live",
            [(0, 10), (1, 20)],
        ),
        (
            "WITH excluded AS (SELECT 'b' AS v UNION ALL SELECT 'c'), rows AS (SELECT ['a', 'b', 'd'] AS items) "
            "SELECT arrayFilter(x -> x NOT IN (SELECT v FROM excluded), items), "
            "arrayFilter(x -> x IN (SELECT v FROM excluded), items), "
            "arrayFilter(x -> x NOT IN (SELECT v FROM excluded WHERE v = 'z'), items) FROM rows",
            [(["a", "d"], ["b"], ["a", "b", "d"])],
        ),
        ("SELECT arrayFilter(x -> x NOT IN (SELECT 2 WHERE false), [NULL, 1])", [([None, 1],)]),
        (
            "WITH excluded AS (SELECT 'b' AS v UNION ALL SELECT NULL) "
            "SELECT arrayFilter(x -> x IN (SELECT v FROM excluded), ['a', NULL]), "
            "arrayFilter(x -> x NOT IN (SELECT v FROM excluded), ['a', NULL])",
            [([None], ["a"])],
        ),
        ("SELECT arrayFilter(x -> x IN (SELECT 1), ['1', '2'])", [(["1"],)]),
        ("SELECT arrayFilter(x -> x IN (SELECT arrayFilter(x -> x > 1, [1, 2])), [[2], [3]])", [([[2]],)]),
        (
            "WITH rows AS (SELECT 1 AS k, 1 AS v UNION ALL SELECT 1, 2) "
            "SELECT k, arrayFilter(x -> x IN (SELECT 1), groupArray(v)) FROM rows GROUP BY k",
            [(1, [1])],
        ),
        (
            "WITH rows AS (SELECT 1 AS v UNION ALL SELECT 1) "
            "SELECT arrayFilter(x -> x IN (SELECT v FROM rows LIMIT 1 BY v), [1, 2])",
            [([1],)],
        ),
        ("SELECT 7 AS n, arrayFilter(n -> n > 1, [1, 2]) AS vals", [(7, [2])]),
        # ClickHouse lets a projection name a part of itself, and inlining the projection must not redefine that name.
        (
            "WITH rows AS (SELECT 1 AS id UNION ALL SELECT 2) "
            "SELECT (id AS y) + 1 AS x, x * 2 AS z, sum(y) OVER () AS total FROM rows WHERE x > 2",
            [(3, 6, 2)],
        ),
        (
            "WITH rows AS (SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'bb' UNION ALL SELECT 3, 'c') "
            "SELECT id, length(name AS label) AS size FROM rows ORDER BY size, id LIMIT 1 BY size",
            [(1, 1), (2, 2)],
        ),
        (
            "WITH rows AS (SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'bb' UNION ALL SELECT 3, 'c') "
            "SELECT DISTINCT length(name AS label) AS size FROM rows ORDER BY id DESC",
            [(1,), (2,)],
        ),
        (
            "WITH rows AS (SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'bb' UNION ALL SELECT 3, 'a') "
            "SELECT id, name FROM rows ORDER BY length(name AS label) DESC, id LIMIT 1 BY label",
            [(2, "bb"), (1, "a")],
        ),
        (
            "WITH rows AS (SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'bb' UNION ALL SELECT 3, 'a') "
            "SELECT id FROM rows ORDER BY id LIMIT 1 BY length(name AS label), label",
            [(1,), (2,)],
        ),
        (
            "WITH rows AS (SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'bb' UNION ALL SELECT 3, 'a') "
            "SELECT id, length(name) AS size FROM rows ORDER BY length(name AS label), id LIMIT 1 BY label",
            [(1, 1), (2, 2)],
        ),
    ],
)
def test_relational_rewrites_preserve_results(query: str, expected: list[tuple[object, ...]]) -> None:
    context = _context_with_trino_table()
    assert context.database is not None
    context.database.tables.add_child(
        TableNode(
            name="right_view",
            table=SavedQuery(
                id="right_view",
                name="right_view",
                query="SELECT 1 AS k, 10 AS v, 0 AS live UNION ALL SELECT 1, 20, 1 UNION ALL SELECT 2, 30, 1",
                fields={
                    "k": IntegerDatabaseField(name="k"),
                    "v": IntegerDatabaseField(name="v"),
                    "live": IntegerDatabaseField(name="live"),
                },
            ),
        )
    )
    sql, _ = prepare_and_print_ast(parse_select(query), context, "trino")
    sql, values = convert_pyformat_placeholders(sql, context.values)
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql, values).fetchall() == expected


@pytest.mark.parametrize(
    "query, expected",
    [
        (
            "SELECT sumOrNull(value), sumOrDefault(value), avgOrDefault(value), countOrNull(), minOrDefault(value) "
            "FROM (SELECT 1 value) WHERE false",
            [(None, 0, 0, None, 0)],
        ),
        (
            "SELECT sumOrNullIf(value, value > 5), sumOrDefaultIf(value, value > 5), countDistinctOrNullIf(value, value > 5) "
            "FROM (SELECT 1 value UNION ALL SELECT 2)",
            [(None, 0, None)],
        ),
        (
            "SELECT sumOrNullIf(value, value > 1) FILTER (WHERE value < 3), countOrDefault(value), countDistinctOrNull(value) "
            "FROM (SELECT 1 value UNION ALL SELECT 2 UNION ALL SELECT 2 UNION ALL SELECT 3)",
            [(4, 4, 3)],
        ),
        (
            "SELECT minOrDefault(value), maxOrNull(value) FROM (SELECT 'value' AS value) WHERE false",
            [("", None)],
        ),
        (
            "SELECT sumOrDefault(value) FROM (SELECT 1 / 2 AS value UNION ALL SELECT 3 / 2)",
            [(2.0,)],
        ),
    ],
)
def test_aggregate_combinators_preserve_empty_and_filtered_results(
    query: str, expected: list[tuple[object, ...]]
) -> None:
    context = _context_with_trino_table()
    sql, _ = prepare_and_print_ast(parse_select(query), context, "trino")
    sql, values = convert_pyformat_placeholders(sql, context.values)
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql, values).fetchall() == expected


def test_lowers_window_count_distinct_without_unsupported_distinct_window_aggregate() -> None:
    context = _context_with_trino_table()

    sql, _ = prepare_and_print_ast(
        parse_select("SELECT countDistinct(user_id) OVER (PARTITION BY created_at) FROM users"),
        context,
        "trino",
    )

    assert "cardinality(array_distinct(filter(array_agg(" in sql
    assert 'OVER (PARTITION BY "users"."created_at")' in sql
    assert "count(DISTINCT" not in sql


@pytest.mark.parametrize(
    ("type_name", "expected"),
    [
        ("Array(String)", "ARRAY(VARCHAR)"),
        ("Nullable(Array(UInt64))", "ARRAY(DECIMAL(20, 0))"),
        ("Decimal(18, 2)", "DECIMAL(18,2)"),
        ("DateTime64(6)", "TIMESTAMP(6)"),
        ("FixedString(8)", "CHAR(8)"),
        ("timestamp with time zone", "TIMESTAMP WITH TIME ZONE"),
    ],
)
def test_renders_allowlisted_trino_cast_types(type_name: str, expected: str) -> None:
    query = parse_select("SELECT user_id FROM users")
    assert isinstance(query, ast.SelectQuery)
    query.select[0] = ast.TypeCast(expr=query.select[0], type_name=type_name)

    sql, _ = prepare_and_print_ast(query, _context_with_trino_table(), "trino")

    assert f" AS {expected})" in sql


@pytest.mark.parametrize(
    "type_name",
    [
        "varchar); DROP TABLE users; --",
        "decimal(39,0)",
        "decimal(2,3)",
        "timestamp(13)",
        "char(1,2)",
    ],
)
def test_rejects_invalid_trino_cast_types(type_name: str) -> None:
    query = parse_select("SELECT user_id FROM users")
    assert isinstance(query, ast.SelectQuery)
    query.select[0] = ast.TypeCast(expr=query.select[0], type_name=type_name)

    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(query, _context_with_trino_table(), "trino")

    assert error.value.feature_code == "TRINO_CAST_TYPE_UNSUPPORTED"


@pytest.mark.parametrize(
    ("query", "expected_suffix"),
    [
        ("SELECT user_id FROM users LIMIT 10 OFFSET 4", "OFFSET 4 ROWS LIMIT 10"),
        (
            "SELECT user_id FROM users ORDER BY user_id LIMIT 10 WITH TIES",
            "FETCH FIRST 10 ROWS WITH TIES",
        ),
        ("SELECT user_id FROM users ORDER BY user_id LIMIT 2147483647", "ASC LIMIT 2147483647"),
        # Trino cannot sort with a LIMIT above 2147483647, and a LIMIT that large cannot cut a result.
        ("SELECT user_id FROM users ORDER BY user_id LIMIT 1000000000000", '"users"."user_id" ASC'),
        ("SELECT user_id FROM users ORDER BY user_id LIMIT 1000000000000 OFFSET 4", "ASC OFFSET 4 ROWS"),
        ("SELECT user_id FROM users ORDER BY user_id LIMIT 1000000000000 WITH TIES", '"users"."user_id" ASC'),
        ("SELECT user_id FROM users ORDER BY user_id LIMIT 2147483647 OFFSET 1", "ASC OFFSET 1 ROWS"),
        # An unsorted LIMIT has no cap in Trino and can cut a nested result, so it stays.
        ("SELECT user_id FROM users LIMIT 2147483648", "LIMIT 2147483648"),
        ("SELECT count() FROM (SELECT user_id FROM users LIMIT 2147483648)", "LIMIT 2147483648)"),
        # Trino keeps the ORDER BY of a subquery only next to OFFSET or LIMIT, so a dropped LIMIT leaves OFFSET 0.
        (
            "SELECT count() FROM (SELECT user_id FROM users ORDER BY user_id LIMIT 2147483648)",
            "ASC OFFSET 0 ROWS)",
        ),
        (
            "SELECT count() FROM (SELECT user_id FROM users ORDER BY user_id LIMIT 2147483647 OFFSET 1)",
            "ASC OFFSET 1 ROWS)",
        ),
        (
            "SELECT count() FROM (SELECT user_id FROM users ORDER BY user_id LIMIT 9999999999 WITH TIES)",
            "ASC OFFSET 0 ROWS)",
        ),
    ],
)
def test_prints_trino_limit_syntax(query: str, expected_suffix: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")

    assert sql.endswith(expected_suffix)


@pytest.mark.parametrize(
    "limit, expected_suffix", [(10, "OFFSET 4 ROWS LIMIT 10"), (2**40, "OFFSET 4 ROWS LIMIT 1099511627776")]
)
def test_prints_trino_limit_syntax_after_set_operation(limit: int, expected_suffix: str) -> None:
    query = parse_select("SELECT user_id FROM users UNION ALL SELECT user_id FROM users")
    assert isinstance(query, ast.SelectSetQuery)
    query.limit = ast.Constant(value=limit)
    query.offset = ast.Constant(value=4)

    sql, _ = prepare_and_print_ast(query, _context_with_trino_table(), "trino")

    assert sql.endswith(expected_suffix)


@pytest.mark.parametrize("pretty", [False, True])
@pytest.mark.parametrize("nested", [False, True])
def test_set_query_ctes_are_visible_to_every_operand(pretty: bool, nested: bool) -> None:
    query = "WITH seed AS (SELECT 7 AS n) SELECT n FROM seed LIMIT 1 UNION ALL SELECT n FROM seed"
    if nested:
        query = f"SELECT n FROM ({query})"

    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino", pretty=pretty)

    compact = " ".join(sql.split())
    assert 'WITH "seed" AS (SELECT 7 AS "n")' in compact
    assert '(SELECT "seed"."n" FROM "seed" LIMIT 1) UNION ALL (SELECT "seed"."n" FROM "seed")' in compact
    assert compact.count('WITH "seed"') == 1
    if not nested:
        assert compact.startswith("WITH ")


@pytest.mark.parametrize("branch_is_set", [False, True])
@pytest.mark.parametrize("branch_first", [False, True])
def test_set_operand_preserves_branch_local_cte_scope(branch_is_set: bool, branch_first: bool) -> None:
    branch = "WITH seed AS (SELECT 11 AS n) SELECT n FROM seed"
    if branch_is_set:
        branch += " UNION ALL SELECT n FROM seed"
    outer = "WITH seed AS (SELECT 7 AS n) SELECT n FROM seed"
    query = f"({branch}) UNION ALL ({outer})" if branch_first else f"{outer} UNION ALL ({branch})"

    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")

    assert 'WITH "seed" AS (SELECT 7 AS "n") ' in sql
    assert 'WITH "seed" AS (SELECT 11 AS "n") ' in sql
    assert "(SELECT * FROM (WITH " in sql


def test_aligns_string_and_uuid_set_columns_as_varchar() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT user_id AS value FROM users UNION ALL SELECT uuid AS value FROM users"),
        _context_with_trino_table(),
        "trino",
    )

    assert 'CAST("users"."user_id" AS VARCHAR)' in sql
    assert 'CAST("users"."uuid" AS VARCHAR)' in sql


def test_casts_numeric_value_for_string_in_subquery() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT id FROM users WHERE id IN (SELECT user_id FROM users)"),
        _context_with_trino_table(),
        "trino",
    )

    assert 'CAST("users"."id" AS VARCHAR) IN (SELECT "users"."user_id"' in sql


def test_rejects_non_literal_trino_limit() -> None:
    query = parse_select("SELECT user_id FROM users")
    assert isinstance(query, ast.SelectQuery)
    query.limit = ast.Call(name="least", args=[ast.Constant(value=10), ast.Constant(value=20)])

    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(query, _context_with_trino_table(), "trino")

    assert error.value.feature_code == "TRINO_ROW_COUNT_NON_LITERAL"


def test_rejects_with_fill_before_printing_invalid_trino_sql() -> None:
    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(
            parse_select("SELECT user_id FROM users ORDER BY user_id WITH FILL"),
            _context_with_trino_table(),
            "trino",
        )

    assert error.value.feature_code == "TRINO_WITH_FILL_UNSUPPORTED"


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("user_id ILIKE 'person-%'", 'lower("users"."user_id") LIKE lower(\'person-%\')'),
        (
            "uniq(user_id, created_at)",
            'count(DISTINCT ROW("users"."user_id", "users"."created_at"))',
        ),
        ("toDateTime64(created_at, 6)", 'CAST("users"."created_at" AS TIMESTAMP(6))'),
        (
            "dateAdd(toDate('2026-01-01'), toIntervalMonth(1))",
            "(CAST('2026-01-01' AS DATE) + (CAST(1 AS BIGINT) * INTERVAL '1' MONTH))",
        ),
        ("date_part('year', created_at)", 'EXTRACT(YEAR FROM "users"."created_at")'),
        (
            "JSONExtractKeysAndValues(properties, 'Float64')",
            'ch_json_extract_keys_and_values_float64(IF(typeof("users"."properties") = \'json\', '
            'json_format(json_extract("users"."properties", \'$\')), CAST("users"."properties" AS VARCHAR)), '
            "'[]', false)",
        ),
        # ClickHouse reads 'Float' as Float32 and 'Int' as Int32.
        ("JSONExtractKeysAndValues(properties, 'Float')", "ch_json_extract_keys_and_values_float32("),
        (
            "JSONExtractKeysAndValues(properties, 'metrics', 1, 'Int')",
            "'[\"metrics\", 1]', false, -2147483648, 2147483647) AS ARRAY(ROW(VARCHAR, INTEGER)))",
        ),
        ("JSONExtractKeysAndValues(properties, 'Int64')", "false, -9223372036854775807 - 1, 9223372036854775807)"),
        # A Nullable type keeps a JSON null as a NULL value instead of dropping the key.
        (
            "JSONExtractKeysAndValues(properties, 'Nullable(UInt8)')",
            "'[]', true, 0, 255) AS ARRAY(ROW(VARCHAR, SMALLINT)))",
        ),
        ("['a', 'b'][2:]", "slice(ARRAY['a', 'b'], 2, 2147483647)"),
    ],
)
def test_prints_additional_semantics_safe_trino_expressions(expression: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT {expression} FROM users"),
        _context_with_trino_table(),
        "trino",
    )

    assert expected in sql


@pytest.mark.parametrize(
    "expression, expected",
    [
        ("sumArray([1, 2])", "CAST(0 AS BIGINT)"),
        ("sumArgMin(3, 1)", "__hogql_arg_row[2] = __hogql_extreme"),
        ("maxArgMax('value', 2)", "array_max(transform(__hogql_value_rows"),
        ("countArgMin(1)", "array_agg(ROW(1, 1))"),
        ("countArgMinOrNull(NULL, 1)", "IF(cardinality(__hogql_value_rows) = 0, NULL"),
        ("countDistinctArgMinOrNull(NULL, 1)", "IF(cardinality(__hogql_value_rows) = 0, NULL"),
        ("avgArgMaxOrDefaultIf(3, 1, false)", "FILTER (WHERE (false))"),
        ("sumArgMin(1, 0.0 / 0.0)", "NaN selection keys are not supported"),
        ("minArgMin(0.0 / 0.0, 1)", "NaN argument-selection values are not supported"),
        ("medianExact(1)", "IF(cardinality(__hogql_quantile_values) = 0, 0"),
        ("medianExactLow(1)", "ceil(0.5 * cardinality(__hogql_quantile_values))"),
        ("medianExactHigh(1)", "floor(0.5 * cardinality(__hogql_quantile_values))"),
        ("medianExact(0.0 / 0.0)", "NOT is_nan(__hogql_quantile_value)"),
        ("quantileExact(0.5)(1.0)", "IF(cardinality(__hogql_quantile_values) = 0, nan()"),
        ("avgWeighted(1.5, 2)", "CAST(truncate(__hogql_pair[1]) AS BIGINT)"),
        ("avgWeighted(1, 2.0)", "ROW(numerator DOUBLE, denominator DOUBLE)"),
        ("avgWeightedIf(1, 2.0, false)", "FILTER (WHERE (false))"),
        ("skewPopIf(1, false)", "__hogql_state[4]"),
        ("skewSamp(1)", "__hogql_state[1] - 1e0"),
        ("kurtPop(1)", "__hogql_state[5]"),
        ("kurtSampIf(1, false)", "FILTER (WHERE (false))"),
        ("simpleLinearRegression(1, 2)", "ROW(n DOUBLE, sx DOUBLE, sy DOUBLE, sxx DOUBLE, sxy DOUBLE)"),
        ("locate('ç', 'éç', 2)", "to_hex(to_utf8(__hogql_locate[2]))"),
        ("hasSubsequence('abc', 'ac')", "__hogql_position + __hogql_relative"),
        ("hasSubsequenceCaseInsensitive('AbÇ', 'aBç')", "'ABCDEFGHIJKLMNOPQRSTUVWXYZ'"),
        ("hasSubsequenceUTF8('aéç', 'aç')", "regexp_extract_all(__hogql_subsequence[1], '(?s).')"),
        (
            "hasSubsequenceCaseInsensitiveUTF8('AbÇ', 'aBç')",
            "UTF-8 case conversion with a different byte length is not supported",
        ),
        (
            "countSubstringsCaseInsensitiveUTF8('ÄäA', 'ä', 1)",
            "length(to_utf8(lower(__hogql_character)))",
        ),
        ("splitByNonAlpha('é_foo-你好-42')", "'[\\p{L}\\p{N}]+'"),
        ("alphaTokens('é_foo-你好-42', 1)", "'[A-Za-z]+'"),
        ("tokens('é_foo-你好-42')", "'[\\p{L}\\p{N}]+'"),
        (
            "queryStringAndFragment('https://example.com/p?x#f')",
            "concat(coalesce(regexp_extract(split_part(__hogql_url, '#', 1), '\\?(.*)$', 1), ''), '#',",
        ),
        ("pathFull('https://example.com/p?#f')", "strpos(split_part(__hogql_url, '#', 1), '?') > 0"),
        ("btrim('xyxabcxy', 'xy')", "trim("),
        ("translateUTF8('héllo', 'élo', 'ÉXY')", "translate("),
        ("toNullableString(1)", "CAST(1 AS VARCHAR)"),
        ("extractURLParameters('/p?x=a%20b&flag')", "split(coalesce(regexp_extract("),
        ("extractURLParameterNames('/p?x=a%20b&flag')", "split_part(__hogql_parameter, '=', 1)"),
        ("defaultValueOfTypeName('UInt64')", "CAST(0 AS DECIMAL(20, 0))"),
        ("defaultValueOfTypeName('Array(Int64)')", "CAST(ARRAY[] AS ARRAY(BIGINT))"),
        ("groupUniqArrayArray([1, 2])", "array_distinct(filter(flatten(__hogql_arrays)"),
        ("groupUniqArrayArrayIf(1)([1, 2], false)", "slice(array_distinct("),
        ("groupArrayMovingSumIf(1, false)", "ROW(total BIGINT, items ARRAY(BIGINT))"),
        ("groupArrayMovingAvg(1)", "__hogql_total / cardinality(__hogql_moving_values)"),
        ("xor(1, 0, 1)", "reduce(ARRAY[CAST(1 AS BOOLEAN), CAST(0 AS BOOLEAN), CAST(1 AS BOOLEAN)]"),
        ("throwIf(0, 'stop')", "IF(CAST(0 AS BOOLEAN), fail("),
        ("isValidUTF8('abc')", "IS NULL, NULL, true"),
        ("regexpQuoteMeta('a.b')", "regexp_replace("),
        ("encodeURLFormComponent('a b')", "url_encode("),
        ("decodeURLFormComponent('a+b')", "url_decode("),
        ("isIPv4String('1.2.3.4')", "all_match(transform(split(__hogql_ip, '.')"),
        ("isIPv6String('::1')", "TRY_CAST(__hogql_ip AS IPADDRESS) IS NOT NULL"),
        ("isIPAddressInRange('1.2.3.4', '1.2.3.0/24')", "contains("),
        ("IPv4StringToNum('1.2.3.4')", "__hogql_total * 256 + __hogql_octet"),
        ("IPv4StringToNumOrDefault('bad')", "IF(regexp_like(__hogql_ip"),
        ("IPv4StringToNumOrNull('bad')", ", NULL)"),
        ("IPv4NumToString(16909060)", "array_join(transform(ARRAY[24, 16, 8, 0]"),
        ("to_timestamp(1704164645)", "CAST(from_unixtime(CAST(1704164645 AS DOUBLE)) AS TIMESTAMP)"),
        ("timeStampAdd(toDateTime('2024-01-02'), toIntervalDay(2))", " + "),
        ("timeStampSub(toDateTime('2024-01-02'), toIntervalHour(2))", " - "),
        ("timeSlot(toDateTime('2024-01-02 03:14:59'))", "-mod(minute("),
        ("toTime(toDateTime('2024-01-02 03:14:59'))", "TIMESTAMP '1970-01-02 00:00:00'"),
        ("timeSlots(toDateTime('2024-01-02 03:14:59'), 3600)", "BIGINT '1800'"),
        ("regexpExtract('abc123', '([a-z]+)([0-9]+)', 2)", "regexp_extract("),
        ("extractGroups('a1', '([a-z])([0-9])')", "IS NULL, ARRAY[], ARRAY["),
        ("extractAllGroupsVertical('a1 b2', '([a-z])([0-9])')", "__hogql_index -> ARRAY["),
        ("extractAllGroupsHorizontal('a1 b2', '([a-z])([0-9])')", "ARRAY[transform("),
        ("initcap('foo-bar_bAZ 123abc')", "ROW(at_word_start BOOLEAN, value VARCHAR)"),
        ("dateName('weekday', toDateTime('2024-01-02'))", "date_format(CAST("),
        (
            "date_bin(toIntervalMinute(15), toDateTime('2024-01-02 03:14:59'), toDateTime('2024-01-02 00:07:00'))",
            "date_diff('second', __hogql_date_bin[2], __hogql_date_bin[1]) / 900e0",
        ),
        ("hasToken('foo bar', 'bar')", "regexp_like(__hogql_token_args[1], concat("),
        ("hasTokenOrNull('foo', 'f.o')", "NULL"),
        ("hasTokenCaseInsensitive('Foo BAR', 'bar')", "translate(__hogql_token_args[1]"),
        ("hasTokenCaseInsensitiveOrNull('FOO', 'f_o')", "^[A-Za-z0-9\\P{ASCII}]+$"),
        ("netloc('https://u:p@example.com:8080/a')", "(?:[A-Za-z][A-Za-z0-9+.-]*:)?//"),
        ("URLHierarchy('https://example.com/a/b?x=1#f')", "__hogql_position IN"),
        ("URLPathHierarchy('https://example.com/a/b?x=1#f')", "__hogql_position - length(__hogql_authority)"),
        ("cutURLParameter('https://example.com/p?x=1&y=2', 'x')", "__hogql_match_position"),
        ("encodeXMLComponent('<a&b>')", "'&apos;'"),
        ("decodeXMLComponent('&lt;&#65;&gt;')", "__hogql_xml_entity -> chr("),
        ("JSONType('{\"x\": 1}', 'x')", "WHEN __hogql_json_type IN ('true', 'false')"),
        (
            "UUIDv7ToDateTime(toUUID('01a09219-c11f-7429-a26e-794d5a382dd4'))",
            "from_base(substr(replace(CAST(",
        ),
        ("make_timestamp(2024, 1, 2, 3, 4, 5.25)", "CAST(truncate(DOUBLE '5.25') AS BIGINT)"),
        (
            "make_timestamptz(2024, 1, 2, 3, 4, 5, 'America/New_York')",
            "with_timezone(IF(TRY_CAST(format(",
        ),
        ("sortablesemver('v1.2.3-beta')", "ARRAY[CAST(NULL AS BIGINT)]"),
        ("pointInEllipses(5.0, 5.0, 0.0, 0.0, 1.0, 1.0, 5.0, 5.0, 2.0, 2.0)", " OR power(("),
        ("ifNotFinite(0.0 / 0.0, 9.0)", "IF(is_finite(CAST("),
        ("ngrams('hello', 2)", "substr(__hogql_ngram_args[1], __hogql_position"),
        ("hasAllTokens('foo bar', ['foo', 'bar'])", "all_match(__hogql_token_array_args[2]"),
        ("hasAnyTokens('foo bar', ['x', 'bar'])", "any_match(__hogql_token_array_args[2]"),
        ("mapPopulateSeries(map(1, 10, 3, 30), 5)", "map_from_entries(transform("),
        ("extractIPv4Substrings('a 1.2.3.4 b 999.2.3.4')", "25[0-5]"),
        ("indexHint(1 = 1)", "SELECT 1"),
        ("accurateCast(255, 'UInt8')", "DECIMAL '255'"),
        ("accurateCastOrNull(1.5, 'Int64')", "= truncate("),
        ("base58Encode('PostHog')", "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"),
        ("bar(5.5, 0, 10, 10)", "substr('▏▎▍▌▋▊▉'"),
        ("toIPv4('01.2.3.4')", "CAST(array_join(transform(ARRAY[24, 16, 8, 0]"),
        ("toIPv4(16909060)", "__hogql_ipv4 BETWEEN 0 AND 4294967295"),
        ("toIPv4OrDefault('bad', toIPv4('5.6.7.8'))", "fail('Invalid IPv4 address')"),
        ("toIPv4OrNull('bad')", "CAST(NULL AS IPADDRESS)"),
        ("toIPv4OrZero('bad')", "CAST('0.0.0.0' AS IPADDRESS)"),
        ("IPv4CIDRToRange(toIPv4('192.0.2.129'), 24)", "IPv4 CIDR prefix must be between 0 and 32"),
        ("format('{{}} {}', 12, 99)", "CAST(12 AS VARCHAR)"),
        ("ngramDistanceCaseInsensitive('ABCdef', 'bcDE')", "translate(CAST("),
        ("ngramDistanceUTF8('abcdef', 'bcde')", "MAP(VARCHAR, BIGINT)"),
        ("ngramSearch('abcdef', 'bcde')", "map_values(__hogql_ngram_maps[2])"),
        ("ngramSearchCaseInsensitive('ABCdef', 'bcDE')", "least("),
        ("ngramSearchUTF8('abcdef', 'abcf')", "substr(__hogql_ngram_args[1], __hogql_left_index, 3)"),
        ("timeZoneOffset(toDateTime('2024-01-01', 'America/New_York'))", "timezone_hour("),
        ("toWeek(toDate('2018-12-31'), 3)", "CASE __hogql_week[2]"),
        ("toYearWeek(toDate('2018-12-31'), 3)", "year(__hogql_week[1]) * 100"),
        ("to_char(toDateTime('2024-05-17 12:34:56'), '%Y-%m-%d')", "date_format("),
        ("toStartOfISOYear(toDate('2018-12-31'))", "year_of_week("),
        ("toStartOfWeek(toDate('2024-01-03'), 8)", "date_add('day', -1, date_trunc('week'"),
        ("toStartOfWeek(toDate('2024-01-03'), 9)", "date_trunc('week'"),
        ("formatReadableSize(1536)", "ARRAY['B', 'KiB', 'MiB'"),
        ("formatReadableDecimalSize(1500)", "ln(1000e0)"),
        ("formatReadableQuantity(1234567)", "'vigintillion'"),
        ("roundToExp2(7)", "reduce(sequence(0, 62), BIGINT '0'"),
        ("roundToExp2(-7.5)", "sign(__hogql_round_to_exp2) * power(2e0"),
        ("gcd(-48, 18)", "mod(__hogql_state[1], __hogql_state[2])"),
        ("lcm(-21, 6)", "abs(__hogql_integer_pair[1] /"),
        ("arrayAUC([0.1, 0.4, 0.35, 0.8], [0, 0, 1, 1])", "group_positive BIGINT"),
        ("maxIntersections(1, 2)", "maximum_count BIGINT"),
        ("maxIntersectionsIf(1, 2, false)", "FILTER (WHERE (false))"),
        ("maxIntersectionsPosition(1, 2)", "__hogql_intersection_state[3]"),
        ("maxIntersectionsPositionIf(1, 2, false)", "__hogql_intersection_state[3]"),
        ("medianExactWeighted(3, 2)", "ROW(total BIGINT, cumulative ARRAY(BIGINT))"),
        ("medianExactWeightedIf(3, 2, false)", "FILTER (WHERE (false))"),
        ("quantiles(0, 0.5, 1)(3)", "ARRAY[DOUBLE '0', DOUBLE '0.5', DOUBLE '1']"),
        ("quantilesIf(0.5)(3, false)", "FILTER (WHERE (false))"),
        ("deltaSumIf(3, false)", "ROW(seen BOOLEAN, previous BIGINT, total BIGINT)"),
        ("groupArrayInsertAtIf('x', 2, false)", "__hogql_row[2] = __hogql_position"),
        ("sumForEach([1, 2])", "cardinality(__hogql_row) >= __hogql_position"),
        ("avgForEachOrNullIf([1, NULL], 0)", "FILTER (WHERE (CAST(0 AS BOOLEAN)))"),
        ("countDistinctMap(map('a', 1))", "cardinality(array_distinct(__hogql_values))"),
        ("minMapOrDefault(map('a', 'value'))", "coalesce(array_min(__hogql_values), '')"),
        ("arrayReduce('sum', [1, 2])", "CAST(0 AS BIGINT)"),
        ("arrayReduce('sumMap', [map('a', 1), map('a', 2)])", "map_from_entries(transform("),
        ("arrayCumSum([1, -3, 2])", "ROW(total BIGINT, items ARRAY(BIGINT))"),
        ("arrayCumSumNonNegative([1, -3, 2])", "greatest(__hogql_scan_state[1] + __hogql_item, 0)"),
        ("arrayCumSum(value -> value / 2, [1, 2])", "ROW(total DOUBLE, items ARRAY(DOUBLE))"),
        ("arraySum(value -> value * 2, [1, 2])", 'reduce(transform(ARRAY[1, 2], "value" -> ("value" * 2)), '),
        ("arrayMax(value -> value * 2, [1, 2])", 'array_max(transform(ARRAY[1, 2], "value" -> ("value" * 2)))'),
        ("arrayMin(value -> value * 2, [1, 2])", 'array_min(transform(ARRAY[1, 2], "value" -> ("value" * 2)))'),
        ("arrayMax(value -> toString(value), [1, 2]) = '2'", "))) = '2')"),
        ("arrayMin(value -> toString(value), [1, 2]) = '2'", "))) = '2')"),
        ("arrayResize(arrayCumSum(value -> value / 2, [1, 2]), 4)", "repeat(DOUBLE '0',"),
        ("arrayFill(value -> value > 0, [0, 1, 0])", "element_at(__hogql_filled, -1)"),
        ("arrayReverseFill(value -> value > 0, [0, 1, 0])", "reverse(reduce(reverse(zip("),
        ("arraySplit(value -> value > 0, [0, 1, 0])", "element_at(__hogql_flags, __hogql_position)"),
        ("arrayReverseSplit(value -> value > 0, [0, 1, 0])", "element_at(__hogql_flags, __hogql_position - 1)"),
        ("L1Normalize((3, 4))", "element_at(__hogql_vectors[1], 2) / __hogql_norm"),
        ("L2Normalize((3, 4))", "__hogql_vectors[2]"),
        ("LinfNormalize((3, 4))", "array_max(transform("),
        ("LpNormalize((3, 4), 2)", "Lp exponent must be at least one and not infinite"),
        ("LpNorm([3, 4], 2)", "power(reduce("),
        ("LpNorm([3, 4], 0.0 / 0.0)", "is_nan(CAST(__hogql_vectors[2] AS DOUBLE))"),
        ("tuplePlus(L2Normalize((3, 4)), (1, 2))", "(__hogql_tuple_args[1][2] + __hogql_tuple_args[2][2])"),
        ("LpDistance((3, 4), (0, 0), 2)", "LpDistance requires equal vector lengths"),
        ("roundDown(7, [10, 0, 5])", "roundDown requires a non-empty boundary array"),
        ("roundDown(0.0 / 0.0, [0, 1, 5])", "IF(is_nan(CAST(__hogql_round[1] AS DOUBLE)), __hogql_round[1]"),
        ("roundAge(17)", "WHEN __hogql_age < 18 THEN 17"),
        ("roundDuration(15)", "WHEN __hogql_duration < 36000 THEN 18000"),
        ("factorial(20)", "2432902008176640000"),
        ("factorial(NULL)", "transform(ARRAY[NULL], __hogql_factorial"),
        ("avgArrayIf([1, 2], 1)", "FILTER (WHERE (CAST(1 AS BOOLEAN)))"),
        ("minArrayOrNullIf([1], false)", "IF(count(ARRAY[1]) FILTER (WHERE (false)) = 0, NULL"),
        ("countDistinctArray([1, 1, 2])", "cardinality(array_distinct(__hogql_values))"),
        ("arrayLast(value -> value > 1, [1, 2])", 'element_at(filter(ARRAY[1, 2], "value" -> ("value" > 1)), -1)'),
        ("arrayResize([1], 3)", "repeat(0,"),
        ("arrayResize([[1]], 3)", "repeat(ARRAY[],"),
        ("arrayResize([1, NULL], 3)", "element_at(ARRAY[1, NULL], cardinality(ARRAY[1, NULL]) + 1)"),
        ("tuplePlus((1, 2), (3, 4))", "(__hogql_tuple_args[1][2] + __hogql_tuple_args[2][2])"),
        ("tupleToNameValuePairs((1, 2))", "__hogql_named_tuple[2]"),
        ("tupleDivide((1, 2), (3, 4))", "CAST(__hogql_tuple_args[1][1] AS DOUBLE)"),
        ("tupleNegate(tuplePlus((1, 2), (3, 4)))", "(-__hogql_tuple_args[1][2])"),
        (
            "tupleHammingDistance((1, NULL), (2, NULL))",
            "CAST(__hogql_tuple_args[1][2] != __hogql_tuple_args[2][2] AS BIGINT)",
        ),
        ("multiSearchAllPositions('éx', ['x'])", "length(to_utf8(substr("),
        ("multiSearchFirstIndexUTF8('abc', ['c', 'a'])", "array_position(transform("),
        ("multiSearchFirstPositionUTF8('abc', ['c', 'a'])", "coalesce(array_min(filter("),
        (
            "multiSearchAnyCaseInsensitiveUTF8('İ', ['i'])",
            "UTF-8 case conversion with a different byte length is not supported",
        ),
    ],
)
def test_prints_type_aware_and_search_rewrites(expression: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(f"SELECT {expression}"), _context_with_trino_table(), "trino")
    assert expected in sql


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("arrayStringConcat(['a', 'b'])", "array_join(ARRAY["),
        ("endsWith(user_id, '1')", "substr("),
        ("appendTrailingCharIfAbsent(user_id, '/')", "substr("),
        ("tryBase64Decode(user_id)", "mod(length("),
        ("reinterpretAsUUID(id)", "format('%016x0000000000000000'"),
        ("cutToFirstSignificantSubdomain(user_id)", "cardinality("),
        ("path(user_id)", "strpos("),
        ("pathFull(user_id)", "strpos(__hogql_url, '/') = 0"),
        ("indexHint(id)", "SELECT 1 FROM"),
        ("JSONExtractInt(user_id)", "coalesce(TRY(CAST(json_extract_scalar("),
        ("JSONExtractKeys(user_id)", "coalesce(TRY(map_keys("),
        ("JSON_VALUE(user_id, '$.key')", "coalesce(TRY(json_value("),
        ("make_date(2, 2, 2)", "DATE '1970-01-01'"),
        ("make_timestamp(2, 2, 2, 2, 2, 2)", "TIMESTAMP '1970-01-01 00:00:00'"),
        ("stddevSamp(id)", "coalesce(stddev_samp("),
        ("toStartOfYear(created_at)", "CAST(date_trunc('year'"),
        (
            "mapApply((key, value) -> (concat(key, 'x'), value + 1), map('a', 1))",
            "map_from_entries(transform(map_entries(transform_values(",
        ),
        ("percentile_cont(0.5) WITHIN GROUP (ORDER BY id)", "__hogql_percentile_values"),
        ("percentile_disc(0.5) WITHIN GROUP (ORDER BY id)", "greatest(CAST(ceil("),
        ("isLikelyBot(properties.user_agent, properties.ip)", " IN (IPADDRESS '"),
    ],
)
def test_prints_live_parity_regressions(expression: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT {expression} FROM users"), _context_with_trino_table(), "trino"
    )
    assert expected in sql


_OFFICE_CIDR_RULE = CustomBotRule(
    id="1",
    name="Office crawler",
    combiner=FilterLogicalOperator.AND_,
    items=[
        CustomBotCondition(id="c1", key=CustomBotField.FIELD_IP, matcher=CustomBotMatcher.CIDR, pattern="192.0.2.0/24")
    ],
)


@pytest.mark.parametrize("custom_rules", [[], [_OFFICE_CIDR_RULE]], ids=["built_in_rules", "custom_cidr_rule"])
def test_prints_the_bot_ip_lookup_once(custom_rules: list[CustomBotRule]) -> None:
    context = _context_with_trino_table()
    context.modifiers.customBotDefinitions = custom_rules
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT getBotName(properties.$raw_user_agent, properties.$ip) FROM users"), context, "trino"
    )
    last_built_in_network = re.findall(r"IPADDRESS '[^']+'", sql)[-1]
    assert sql.count(last_built_in_network) == 1


def test_masks_the_client_ip_once_per_bot_ip_prefix_length() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT getTrafficType(properties.$raw_user_agent, properties.$ip) FROM users"),
        _context_with_trino_table(),
        "trino",
    )
    masked_prefix_lengths = re.findall(r"least\(CAST\((\d+) AS BIGINT\), 128\)", sql)
    assert len(masked_prefix_lengths) == len(set(masked_prefix_lengths))


def test_preserves_legacy_clickhouse_array_reverse_sort_mapping() -> None:
    context = _context_with_trino_table()
    context.team_id = 1
    sql = print_prepared_ast(
        resolve_types(parse_select("SELECT arrayReverseSort([3, 1, 2]) AS values"), context, "clickhouse"),
        context,
        "clickhouse",
    )
    assert "arraySort([3, 1, 2])" in sql


@pytest.mark.parametrize(
    "name",
    sorted(name for name in TRINO_AGGREGATE_COMBINATORS if name.startswith("median")),
)
@pytest.mark.parametrize("window", ["", " OVER ()"], ids=["aggregate", "window"])
def test_prints_all_median_aggregate_combinators(name: str, window: str) -> None:
    _, mode, _, conditional = TRINO_AGGREGATE_COMBINATORS[name]
    canonical_name = next(candidate for candidate in HOGQL_AGGREGATIONS if candidate.lower() == name)
    if mode in {"Array", "ForEach"}:
        args = ["[1.0, 2.0]"]
    elif mode == "Map":
        args = ["map('a', 1.0)"]
    elif mode in {"ArgMin", "ArgMax"}:
        args = ["1.0", "1"]
    else:
        args = ["1.0"]
    if conditional:
        args.append("true")

    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT {canonical_name}({', '.join(args)}){window}"), _context_with_trino_table(), "trino"
    )

    assert "array_sort(" in sql
    assert "median(" not in sql.lower()


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("endsWith(user_id, '1')", "substr(\"users\".\"user_id\", -length('1')) = '1'"),
        ("mapFromArrays(['a'], [1])", "map(ARRAY['a'], ARRAY[1])"),
        (
            "mapUpdate(mapFromArrays(['a'], [1]), mapFromArrays(['a'], [2]))",
            "map_concat(map(ARRAY['a'], ARRAY[1]), map(ARRAY['a'], ARRAY[2]))",
        ),
        ("in(user_id, ('a', 'b'))", "\"users\".\"user_id\" IN ('a', 'b')"),
        ("notIn(user_id, ('a', 'b'))", "\"users\".\"user_id\" NOT IN ('a', 'b')"),
        ("user_id IN ['violet', 'amber']", "\"users\".\"user_id\" IN ('violet', 'amber')"),
        ("user_id NOT IN ['violet']", '"users"."user_id" NOT IN (\'violet\')'),
        ("in(user_id, ['violet'])", '"users"."user_id" IN (\'violet\')'),
        ("notIn(user_id, [])", "SELECT TRUE FROM"),
        ("user_id IN []", "SELECT FALSE FROM"),
        ("(1, 2) IN []", "SELECT FALSE FROM"),
        ("notIn((1, 2), [])", "SELECT TRUE FROM"),
        ("NULL IN []", "SELECT FALSE FROM"),
        ("NULL NOT IN []", "SELECT TRUE FROM"),
        ("arrayMap(x -> x IN [], [1, 2])", 'transform(ARRAY[1, 2], "x" -> FALSE)'),
        ("arrayFilter(x -> x NOT IN [], [1, 2])", 'filter(ARRAY[1, 2], "x" -> TRUE)'),
        ("arrayMap(x -> in(x, []), [1, 2])", 'transform(ARRAY[1, 2], "x" -> FALSE)'),
        ("user_id IN ['violet', NULL]", '"users"."user_id" IN (\'violet\', NULL)'),
        ("toDateTime(created_at, 'UTC')", 'with_timezone(CAST("users"."created_at" AS TIMESTAMP),'),
        ("toTimeZone(created_at, 'America/Toronto')", "at_timezone(with_timezone(CAST("),
        ("parseDateTime(user_id, '%Y-%m-%d')", 'TRY(date_parse("users"."user_id",'),
        ("dateAdd('day', 2, created_at)", 'date_add(\'day\', 2, "users"."created_at")'),
        ("dateSub('day', 2, created_at)", 'date_add(\'day\', -(2), "users"."created_at")'),
        ("date_diff('day', created_at, created_at)", 'date_diff(\'day\', "users"."created_at"'),
        ("dateTrunc('month', created_at, 'UTC')", "date_trunc('month', at_timezone("),
        ("toISOWeek(created_at)", 'EXTRACT(WEEK FROM "users"."created_at")'),
        ("toISOYear(created_at)", 'EXTRACT(YEAR_OF_WEEK FROM "users"."created_at")'),
        ("toYYYYMM(created_at)", 'CAST(date_format("users"."created_at", \'%Y%m\') AS INTEGER)'),
        ("toYYYYMMDD(created_at)", 'CAST(date_format("users"."created_at", \'%Y%m%d\') AS INTEGER)'),
        (
            "toYYYYMMDDhhmmss(created_at)",
            'CAST(date_format("users"."created_at", \'%Y%m%d%H%i%s\') AS BIGINT)',
        ),
        ("toLastDayOfWeek(created_at)", "CAST(date_add('day', 5, date_trunc('week',"),
        ("toLastDayOfWeek(created_at, 1)", "CAST(date_add('day', 6, date_trunc('week',"),
        ("toIntervalQuarter(2)", "CAST(2 AS BIGINT) * INTERVAL '3' MONTH"),
        ("toIntervalYear(2)", "CAST(2 AS BIGINT) * INTERVAL '12' MONTH"),
        ("toIntervalWeek(2)", "CAST(2 AS BIGINT) * INTERVAL '7' DAY"),
        ("toIntOrDefault(user_id, 7)", 'COALESCE(TRY_CAST("users"."user_id" AS BIGINT), CAST(7 AS BIGINT))'),
        ("toNullable(user_id)", '"users"."user_id"'),
        ("_toDate(user_id)", 'CAST("users"."user_id" AS DATE)'),
        ("anyIf(user_id, user_id != '')", 'arbitrary("users"."user_id") FILTER (WHERE'),
        ("countIf(user_id, user_id != '')", 'count("users"."user_id") FILTER (WHERE'),
        ("repeat(user_id, 2)", 'ELSE array_join(repeat("users"."user_id", 2), \'\') END'),
        ("5 / 2", "(CAST(5 AS DOUBLE) / CAST(2 AS DOUBLE))"),
        ("divide(5, 2)", "(CAST(5 AS DOUBLE) / CAST(2 AS DOUBLE))"),
        ("not(user_id = '')", '(NOT ("users"."user_id" = \'\'))'),
        ("toMonday(created_at)", 'CAST(date_trunc(\'week\', "users"."created_at") AS DATE)'),
        ("yesterday()", "date_add('day', -1, CURRENT_DATE)"),
        ("md5(user_id)", 'to_hex(md5(to_utf8(CAST("users"."user_id" AS VARCHAR))))'),
        ("cityHash64(user_id) % 10", 'ch_cityhash64("users"."user_id")'),
        ("cityHash64(id)", 'ch_cityhash64("users"."id")'),
        ("cityHash64(-1)", "ch_cityhash64(CAST(-1 AS TINYINT))"),
        ("cityHash64(id = 1)", 'ch_cityhash64(CAST(("users"."id" = 1) AS TINYINT))'),
        ("power(2, 3)", "power(2, 3)"),
        ("ln(2)", "ln(2)"),
        ("log2(2)", "log2(2)"),
        ("cbrt(8)", "cbrt(8)"),
        ("degrees(1)", "degrees(1)"),
        ("radians(1)", "radians(1)"),
        ("pi()", "pi()"),
        ("sign(-1)", "sign(-1)"),
        ("sin(1)", "sin(1)"),
        ("cos(1)", "cos(1)"),
        ("tan(1)", "tan(1)"),
        ("asin(1)", "asin(1)"),
        ("acos(1)", "acos(1)"),
        ("atan(1)", "atan(1)"),
        ("atan2(1, 2)", "atan2(1, 2)"),
        ("trim(' x ', ' ')", "trim(' x ', ' ')"),
        ("ltrim(' x ', ' ')", "ltrim(' x ', ' ')"),
        ("rtrim(' x ', ' ')", "rtrim(' x ', ' ')"),
        ("reverse(user_id)", 'reverse("users"."user_id")'),
        ("replace(user_id, 'a', 'b')", 'replace("users"."user_id",'),
        ("lpad(user_id, 3, '0')", 'lpad("users"."user_id", 3,'),
        ("rpad(user_id, 3, '0')", 'rpad("users"."user_id", 3,'),
        ("e()", "e()"),
        ("toIntervalDay(2)", "(CAST(2 AS BIGINT) * INTERVAL '1' DAY)"),
        ("JSONExtractArrayRaw(properties, 'items')", "transform(CAST(json_extract("),
        ("user_id IN ['a', 'b']", '"users"."user_id" IN ('),
        ("toDateTime(123)", "CAST(from_unixtime(CAST(123 AS DOUBLE)) AS TIMESTAMP)"),
        ("arrayMax([1, 2])", "array_max(ARRAY[1, 2])"),
        (
            "arrayLastIndex(x -> x = 'blue', ['red', 'blue', 'green', 'blue'])",
            "reduce(transform(ARRAY['red', 'blue', 'green', 'blue'],",
        ),
        ("arraySum([1, 2])", "reduce(ARRAY[1, 2], CAST(0 AS DOUBLE)"),
        ("coalesce(nullIf(true, 0), false)", "coalesce(nullif(CAST(true AS INTEGER), 0), CAST(false AS INTEGER))"),
        ("not(2)", "NOT CAST(2 AS BOOLEAN)"),
        ("JSONHas(properties, user_id)", 'json_format(CAST(CAST("users"."user_id" AS VARCHAR) AS JSON))'),
        ("JSONExtractString(properties)", 'json_extract_scalar("users"."properties",'),
        ("created_at + 2", "date_add('second', CAST(2 AS BIGINT)"),
        ("divideDecimal(toDecimal(1, 10), toDecimal(100, 10))", "1) / element_at(transform(ARRAY[100],"),
        (
            "divideDecimal(toDecimal(1, 10), toDecimal(100, 10), 4)",
            "AS DECIMAL(38, 4))",
        ),
        ("arrayAll(x -> x > 0, [1, 2])", 'all_match(ARRAY[1, 2], "x" -> ("x" > 0))'),
        (
            "arrayIntersect([1, 2], [2, 3], [2, 4])",
            "array_intersect(array_intersect(array_distinct(ARRAY[1, 2]), ARRAY[2, 3]), ARRAY[2, 4])",
        ),
        (
            "positionCaseInsensitive(user_id, 'A', 2)",
            'CASE WHEN strpos(lower(substr("users"."user_id", 2)), lower(\'A\')) = 0 THEN 0',
        ),
        ("cutFragment(user_id)", "regexp_replace(\"users\".\"user_id\", '#.*$', '')"),
        (
            "cutQueryStringAndFragment(user_id)",
            "regexp_replace(\"users\".\"user_id\", '[?#].*$', '')",
        ),
        ("cutQueryString(user_id)", "regexp_replace(\"users\".\"user_id\", '\\?.*$', '')"),
        ("path(user_id)", 'url_extract_path("users"."user_id")'),
        ("decodeURLComponent(user_id)", 'url_decode("users"."user_id")'),
        ("trimLeft(user_id)", 'ltrim("users"."user_id")'),
        ("trimRight(user_id)", 'rtrim("users"."user_id")'),
        ("toFloatOrNull(user_id)", 'TRY_CAST("users"."user_id" AS DOUBLE)'),
        ("_toInt16(12)", "CAST(12 AS SMALLINT)"),
        ("to_date(created_at)", 'CAST("users"."created_at" AS DATE)'),
        ("map('key', 1)", "map(ARRAY['key'], ARRAY[1])"),
        (
            "transform(user_id, ['a'], ['A'], 'other')",
            'element_at(transform(ARRAY[ROW("users"."user_id", ARRAY[\'a\'])], __hogql_transform_search -> CASE',
        ),
        ("transform(0, [1], [2], sum(id))", "CASE WHEN contains(ARRAY[1], 0) THEN"),
        ("transform(0, [1], [2], (SELECT 3))", "CASE WHEN contains(ARRAY[1], 0) THEN"),
        ("first_value(user_id)", 'arbitrary("users"."user_id")'),
        (
            "toStartOfDay(created_at, 'America/Toronto')",
            "date_trunc('day', at_timezone(with_timezone(CAST(",
        ),
        ("like(user_id, '%example')", '("users"."user_id" LIKE \'%example\')'),
    ],
)
def test_prints_safe_pr_91053_function_mappings(expression: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT {expression} FROM users"),
        _context_with_trino_table(),
        "trino",
    )

    assert expected in sql


def test_prints_typed_json_map_and_trino_try_cast() -> None:
    query = parse_select("SELECT JSONExtract(properties, 'Map(String, Float64)') FROM users")
    assert isinstance(query, ast.SelectQuery)
    query.select.append(ast.TryCast(expr=ast.Field(chain=["users", "user_id"]), type_name="BIGINT"))

    sql, _ = prepare_and_print_ast(query, _context_with_trino_table(), "trino")

    assert "AS MAP(VARCHAR, JSON))" in sql
    assert "TRY_CAST(__hogql_json_value AS DOUBLE)" in sql
    assert "CAST(0 AS DOUBLE)" in sql
    assert 'TRY_CAST("users"."user_id" AS BIGINT)' in sql


def test_rejects_parse_datetime_format_without_matching_trino_semantics() -> None:
    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(
            parse_select("SELECT parseDateTime(user_id, '%Q') FROM users"),
            _context_with_trino_table(),
            "trino",
        )

    assert error.value.feature_code == "TRINO_DATETIME_FORMAT_UNSUPPORTED"


def test_rejects_map_from_arrays_with_duplicate_keys() -> None:
    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(
            parse_select("SELECT mapFromArrays(['a', 'a'], [1, 2])"),
            _context_with_trino_table(),
            "trino",
        )

    assert error.value.feature_code == "TRINO_MAP_DUPLICATE_KEYS_UNSUPPORTED"


def test_guards_dynamic_map_from_arrays_without_discarding_keys() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT mapFromArrays([user_id, user_id], [1, 2]) FROM users"),
        _context_with_trino_table(),
        "trino",
    )

    assert "all_match(__hogql_args[1], __hogql_key -> __hogql_key IS NOT NULL)" in sql
    assert "cardinality(array_distinct(__hogql_args[1])) = cardinality(__hogql_args[1])" in sql
    assert "map(__hogql_args[1], __hogql_args[2])" in sql
    assert "fail('mapFromArrays requires equal-length arrays with unique, non-null keys')" in sql


@pytest.mark.parametrize(
    "expression",
    [
        "_toInt16(40000)",
    ],
)
def test_rejects_pr_91053_shortcuts_without_matching_trino_semantics(expression: str) -> None:
    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(
            parse_select(f"SELECT {expression}"),
            _context_with_trino_table(),
            "trino",
        )

    assert error.value.feature_code == "TRINO_FUNCTION_UNSUPPORTED"


@pytest.mark.parametrize("identifier", ["parameter%", "nul\0identifier"])
def test_rejects_trino_identifiers_that_can_collide_with_parameter_binding(identifier: str) -> None:
    with pytest.raises(QueryError):
        escape_trino_identifier(identifier)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("any(user_id) OVER ()", 'arbitrary("users"."user_id") OVER ()'),
        ("groupArray(user_id) OVER ()", 'array_agg("users"."user_id") OVER ()'),
        (
            "countIf(user_id != '') OVER ()",
            'count_if(("users"."user_id" != \'\')) OVER ()',
        ),
        (
            "stddevPopIf(length(user_id), length(user_id) > 1) OVER ()",
            'stddev_pop(IF((length("users"."user_id") > 1), length("users"."user_id"), NULL)) OVER ()',
        ),
        (
            "quantileExactIf(0.5)(length(user_id), length(user_id) > 1) OVER ()",
            "filter(coalesce(array_agg(IF(",
        ),
        ("medianExactLow(length(user_id)) OVER ()", "ceil(0.5 * cardinality(__hogql_quantile_values))"),
        ("medianExactHighIf(length(user_id), id > 1) OVER ()", "OVER ()"),
        ("sumArgMin(id, created_at) OVER ()", 'array_agg(ROW("users"."id", "users"."created_at")) OVER ()'),
        ("countArgMaxOrNullIf(id, created_at, id > 1) OVER ()", 'array_agg(IF((("users"."id" > 1)), ROW('),
        ("sumForEach([id]) OVER ()", 'array_agg(ARRAY["users"."id"]) OVER ()'),
        ("avgArrayOrNull([id]) OVER ()", 'count(ARRAY["users"."id"]) OVER ()'),
        ("avgArray([id]) OVER ()", "IF(cardinality(__hogql_values) = 0, nan()"),
        ("sumMap(map('a', id)) OVER ()", "map_from_entries(transform("),
        ("avgWeighted(id, 1.0) OVER ()", 'array_agg(ROW("users"."id", DOUBLE \'1.0\')) OVER ()'),
        ("skewPopIf(id, id > 1) OVER ()", 'array_agg(IF((("users"."id" > 1)), CAST('),
        ("simpleLinearRegression(id, id * 2) OVER ()", "__hogql_state[5] * __hogql_state[1]"),
        ("groupUniqArrayArrayIf([id], id > 1) OVER ()", 'array_agg(IF((("users"."id" > 1)), ARRAY['),
        ("groupArrayMovingSumIf(id, id > 1) OVER ()", 'array_agg(IF((("users"."id" > 1)), CAST('),
        ("groupArrayMovingAvg(id) OVER ()", "ROW(total DOUBLE, items ARRAY(DOUBLE))"),
        ("medianExactWeightedIf(id, 2, id > 1) OVER ()", "__hogql_weights[2]"),
        ("quantilesIf(0, 0.5, 1)(id, id > 1) OVER ()", "approx_percentile("),
        ("deltaSumIf(id, id > 1) OVER ()", 'array_agg(IF((("users"."id" > 1)), CAST('),
        ("groupArrayInsertAtIf(id, id, id > 1) OVER ()", "__hogql_insert_rows"),
        ("maxIntersectionsIf(id, id + 2, id > 1) OVER ()", "__hogql_intersection_state[2]"),
        ("maxIntersectionsPosition(id, id + 2) OVER ()", "__hogql_intersection_state[3]"),
    ],
)
def test_prints_semantics_safe_trino_window_functions(expression: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT {expression} FROM users"),
        _context_with_trino_table(),
        "trino",
    )

    assert expected in sql


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("uniqExact(user_id) OVER ()", 'count(DISTINCT "users"."user_id") OVER ()'),
        (
            "uniqExactIf(user_id, length(user_id) > 1) OVER ()",
            'count(DISTINCT IF((length("users"."user_id") > 1), "users"."user_id", NULL)) OVER ()',
        ),
    ],
)
def test_prints_distinct_trino_window_functions(expression: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT {expression} FROM users"),
        _context_with_trino_table(),
        "trino",
    )

    assert expected in sql


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        (
            "formatDateTime(created_at, '%Y-%m-%d', 'UTC')",
            'date_format(at_timezone(with_timezone(CAST("users"."created_at" AS TIMESTAMP), \'UTC\'),',
        ),
        (
            "toDateTime64('2026-01-02 03:04:05', 3, 'UTC')",
            "with_timezone(CAST('2026-01-02 03:04:05' AS TIMESTAMP(3)), 'UTC')",
        ),
        (
            "topK(2)(user_id)",
            'transform(slice(array_sort(map_entries(histogram("users"."user_id"))',
        ),
    ],
)
def test_prints_extended_trino_function_forms(expression: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT {expression} FROM users"),
        _context_with_trino_table(),
        "trino",
    )

    assert expected in sql


def test_unqualifies_order_by_when_output_alias_shadows_relation_name() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(
            "WITH runs AS (SELECT created_at AS day FROM users) "
            "SELECT runs.day AS day, count() AS runs FROM runs GROUP BY day ORDER BY day DESC, runs DESC"
        ),
        _context_with_trino_table(),
        "trino",
    )

    assert "ORDER BY 1 DESC, 2 DESC" in sql


def test_lowers_offset_in_frame_over_a_full_partition() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT leadInFrame(user_id, 1, '') OVER ("
            "ORDER BY created_at ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING"
            ") FROM users"
        ),
        _context_with_trino_table(),
        "trino",
    )

    assert 'lead("users"."user_id", 1, \'\') OVER (ORDER BY "users"."created_at" ASC)' in sql
    assert "ROWS BETWEEN" not in sql


def test_lowers_lag_in_frame_when_the_offset_is_inside_the_frame() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT lagInFrame(created_at) OVER ("
            "ORDER BY created_at ROWS BETWEEN 1 PRECEDING AND CURRENT ROW"
            ") FROM users"
        ),
        _context_with_trino_table(),
        "trino",
    )

    assert 'lag("users"."created_at") OVER (ORDER BY "users"."created_at" ASC)' in sql
    assert "ROWS BETWEEN" not in sql


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            "SELECT row_number() OVER (ORDER BY created_at ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) FROM users",
            'row_number() OVER (ORDER BY "users"."created_at" ASC)',
        ),
        (
            "SELECT rank() OVER (ORDER BY created_at RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) FROM users",
            'rank() OVER (ORDER BY "users"."created_at" ASC)',
        ),
        (
            "SELECT dense_rank() OVER (ORDER BY created_at ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) FROM users",
            'row_number() OVER (ORDER BY "users"."created_at" ASC)',
        ),
        (
            "SELECT first_value(user_id) OVER w, row_number() OVER w FROM users "
            "WINDOW w AS (ORDER BY created_at ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
            'first_value("users"."user_id") OVER "w", row_number() OVER (ORDER BY "users"."created_at" ASC)',
        ),
    ],
)
def test_drops_the_frame_from_ranking_window_functions(query: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")

    assert expected in sql


@pytest.mark.parametrize(
    ("expression", "feature_code"),
    [
        ("lag(user_id) OVER ()", "TRINO_WINDOW_ORDER_REQUIRED"),
        (
            "lag(user_id) OVER (ORDER BY created_at ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)",
            "TRINO_WINDOW_FRAME_UNSUPPORTED",
        ),
    ],
)
def test_rejects_unsafe_trino_window_shapes(expression: str, feature_code: str) -> None:
    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(
            parse_select(f"SELECT {expression} FROM users"),
            _context_with_trino_table(),
            "trino",
        )

    assert error.value.feature_code == feature_code


@pytest.mark.parametrize("modifier", ["distinct", "filter"])
def test_rejects_aggregate_modifiers_on_scalar_trino_calls(modifier: str) -> None:
    query = parse_select("SELECT toDecimal(user_id, 2) FROM users")
    assert isinstance(query, ast.SelectQuery)
    call = query.select[0]
    assert isinstance(call, ast.Call)
    if modifier == "distinct":
        call.distinct = True
    else:
        call.filter_expr = ast.Constant(value=True)

    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(query, _context_with_trino_table(), "trino")

    assert error.value.feature_code == "TRINO_SCALAR_FUNCTION_MODIFIER_UNSUPPORTED"


def test_lowers_left_any_join_by_deduplicating_the_right_relation() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT users.user_id, other.created_at FROM users "
            "LEFT ANY JOIN users AS other ON users.user_id = other.user_id"
        ),
        _context_with_trino_table(),
        "trino",
    )

    assert "LEFT ANY JOIN" not in sql
    assert 'row_number() OVER (PARTITION BY "__hogql_any_source_0"."user_id")' in sql
    assert 'WHERE ("__hogql_any_ranked_0"."__hogql_any_row_0" = 1)' in sql
    assert ') AS "other" ON ("users"."user_id" = "other"."user_id")' in sql


def test_lowers_any_join_that_reads_no_right_column() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT l.id FROM users l LEFT ANY JOIN users r ON 1 = 1"),
        _context_with_trino_table(),
        "trino",
    )

    assert "LEFT ANY JOIN" not in sql


def test_lowers_multi_key_any_join_with_a_right_expression() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT users.user_id, other.created_at FROM users LEFT ANY JOIN users AS other "
            "ON users.user_id = toString(other.user_id) AND users.created_at = other.created_at"
        ),
        _context_with_trino_table(),
        "trino",
    )

    assert 'PARTITION BY CAST("__hogql_any_source_0"."user_id" AS VARCHAR), "__hogql_any_source_0"."created_at"' in sql
    assert '"users"."user_id" = CAST("other"."user_id" AS VARCHAR)' in sql


@pytest.mark.parametrize(
    "people_column, expected, unread_columns",
    [
        ("people.created_at", '"people"."created_at"', ["_sync_id", "_raw", "plan"]),
        # A property read through a derived table reads the hidden column by its logical name.
        ("people.raw.key", 'json_extract_scalar("people"."raw", \'$["key"]\')', ["_sync_id", "plan"]),
    ],
)
def test_lowers_unaliased_left_any_join(people_column: str, expected: str, unread_columns: list[str]) -> None:
    context = _context_with_trino_table()
    assert context.database is not None
    context.database.tables.add_child(
        TableNode(
            name="people",
            table=DirectTrinoTable(
                name="people",
                fields={
                    "user_id": StringDatabaseField(name="user_id", nullable=False),
                    "created_at": DateTimeDatabaseField(name="created_at", nullable=False),
                    "plan": StringDatabaseField(name="plan", nullable=True),
                    "__sync_id": StringDatabaseField(name="_sync_id", hidden=True),
                    "raw": StringJSONDatabaseField(name="_raw", hidden=True),
                },
                external_data_source_id="source-id",
                trino_catalog="ducklake",
                trino_schema="analytics",
                trino_table_name="people",
                has_complete_columns=False,
            ),
        )
    )
    query = parse_select(
        f"SELECT users.user_id, {people_column} FROM users LEFT ANY JOIN people ON users.user_id = people.user_id"
    )
    sql, _ = prepare_and_print_ast(query, context, "trino")

    assert "LEFT ANY JOIN" not in sql
    assert expected in sql
    assert not [column for column in unread_columns if column in sql]
    assert ') AS "people" ON ("users"."user_id" = "people"."user_id")' in sql


def test_column_restricted_table_reads_only_its_allowed_columns() -> None:
    context = _context_with_trino_table()
    assert context.database is not None
    context.database.tables.add_child(
        TableNode(
            name="people",
            table=DirectTrinoTable(
                name="people",
                fields={"user_id": StringDatabaseField(name="user_id", nullable=False)},
                external_data_source_id="source-id",
                trino_catalog="lake",
                trino_schema="analytics",
                trino_table_name="people",
                column_restricted=True,
            ),
        )
    )

    sql, _ = prepare_and_print_ast(parse_select("SELECT user_id FROM people"), context, "trino")

    assert '(SELECT "user_id" FROM "lake"."analytics"."people")' in sql


@pytest.mark.parametrize(
    "structure, query, expected",
    [
        (
            "`id` String, `tiers` Nullable(String)",
            "SELECT tiers != '[]' FROM prices",
            '("prices"."tiers" != \'[]\')',
        ),
        (
            "`id` String, `tiers` Array(String)",
            "SELECT tiers != '[]' FROM prices",
            '(cardinality("prices"."tiers") != 0)',
        ),
        (
            "`id` String, `tiers` Nullable(Array(String))",
            "SELECT tiers != '[]' FROM prices",
            '(cardinality("prices"."tiers") != 0)',
        ),
        (
            "`id` String, `tiers` Nullable(String)",
            "SELECT p.tiers != '[]' FROM (SELECT tiers FROM prices) AS p",
            '("p"."tiers" != \'[]\')',
        ),
        (
            "`id` String, `tiers` Nullable(String)",
            "SELECT p.tiers != '[]' FROM prices LEFT ANY JOIN prices AS p ON prices.id = p.id",
            '("p"."tiers" != \'[]\')',
        ),
        (
            "`id` String, `tiers` Nullable(String)",
            "SELECT length(t) FROM (SELECT tiers AS t FROM prices UNION ALL SELECT tiers AS t FROM prices)",
            'SELECT length("t")',
        ),
        (
            "`id` String, `tiers` Nullable(String)",
            "WITH p AS (SELECT tiers FROM prices UNION ALL SELECT tiers FROM prices) SELECT length(tiers) FROM p",
            'SELECT length("p"."tiers")',
        ),
    ],
)
def test_curated_array_field_over_a_text_column_compares_as_text(structure: str, query: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_warehouse_prices(structure), "trino")

    assert expected in sql


@pytest.mark.parametrize(
    "structure, query, expected",
    [
        (
            "`id` String, `tiers` Array(String)",
            "SELECT groupArray(tiers)[1] FROM prices",
            "cardinality(__hogql_array_read[1])), ARRAY[], element_at(",
        ),
        (
            "`id` String, `tiers` Nullable(String)",
            "SELECT groupArray(tiers)[1] FROM prices",
            "cardinality(__hogql_array_read[1])), '', element_at(",
        ),
        *(
            (structure, "SELECT tiers[1] FROM prices", 'SELECT element_at("prices"."tiers", 1)')
            for structure in (
                "`id` String, `tiers` Array(Tuple(a Int64, b String))",
                "`id` String, `tiers` Array(Array(Int64))",
                "`id` String, `tiers` Array(UUID)",
            )
        ),
        (
            "`id` String, `tiers` Array(String)",
            "SELECT arrayMap(i -> tiers[i], [1]) FROM prices",
            'IF("prices"."tiers" IS NOT NULL AND ("i" = 0 OR "i" > cardinality("prices"."tiers") '
            'OR "i" < -cardinality("prices"."tiers")), \'\', element_at("prices"."tiers", "i"))',
        ),
    ],
)
def test_warehouse_array_read_defaults_to_the_stored_item_type(structure: str, query: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_warehouse_prices(structure), "trino")

    assert expected in sql


@pytest.mark.parametrize(
    "query",
    [
        "SELECT day + 1 FROM (SELECT arrayJoin(tiers) AS day FROM prices)",
        "WITH d AS (SELECT arrayJoin(tiers) AS day FROM prices) SELECT day + 1 FROM d",
    ],
)
def test_stored_date_array_column_unnests_to_dates(query: str) -> None:
    context = _context_with_warehouse_prices("`id` String, `tiers` Array(Date32)")

    sql, _ = prepare_and_print_ast(parse_select(query), context, "trino")

    assert "date_add('day', CAST(1 AS BIGINT), " in sql


def _context_with_warehouse_prices(structure: str) -> HogQLContext:
    database = Database(include_posthog_tables=False)
    database.tables.add_child(
        TableNode(
            name="prices",
            table=DataWarehouseTable(
                name="prices",
                url="http://example.com/prices",
                format="Parquet",
                structure=structure,
                fields={
                    "id": StringDatabaseField(name="id"),
                    "tiers": StringArrayDatabaseField(name="tiers"),
                },
            ),
        )
    )
    return HogQLContext(
        database=database,
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        limit_top_select=False,
        restricted_properties=set(),
        trino_table_locators={"prices": ("ducklake", "stripe", "prices")},
    )


@pytest.mark.parametrize(
    "constraint",
    [
        "events.person_id = persons.id",
        # The persons relation already has one row per id, so further terms can't add matches.
        "events.person_id = persons.id AND events.properties.email = persons.properties.email",
        "events.person_id = persons.id AND persons.is_identified",
    ],
)
def test_lowers_any_join_to_the_deduplicated_trino_persons_relation(constraint: str) -> None:
    context = HogQLContext(
        database=Database(include_posthog_tables=True),
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        limit_top_select=False,
        restricted_properties=set(),
        trino_table_locators={
            "events": ("tenant", "posthog", "events"),
            "persons": ("tenant", "posthog", "persons"),
            "person_distinct_ids": ("tenant", "posthog", "person_distinct_ids"),
            "raw_person_distinct_ids": ("tenant", "posthog", "person_distinct_ids"),
        },
    )

    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT persons.properties.email FROM events LEFT ANY JOIN persons ON {constraint}"),
        context,
        "trino",
    )

    assert "LEFT ANY JOIN" not in sql
    assert 'FROM "tenant"."posthog"."persons" GROUP BY 1) AS "persons"' in sql
    assert '"persons"."properties___email"' in sql


def test_lowers_left_any_join_against_a_cte() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(
            "WITH right_rows AS (SELECT user_id, created_at FROM users) "
            "SELECT users.user_id, other.created_at FROM users "
            "LEFT ANY JOIN right_rows AS other ON users.user_id = other.user_id"
        ),
        _context_with_trino_table(),
        "trino",
    )

    assert "LEFT ANY JOIN" not in sql
    assert 'row_number() OVER (PARTITION BY "__hogql_any_source_0"."user_id")' in sql
    assert '"right_rows" AS "__hogql_any_source_0"' in sql


def test_keeps_direct_trino_outer_join_columns_unwrapped() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT other.user_id FROM users LEFT JOIN users AS other ON users.id = other.id"),
        _context_with_trino_table(),
        "trino",
    )

    assert "coalesce" not in sql


def test_keeps_outer_join_datetime_columns_unwrapped() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT r.t FROM (SELECT 1 AS k) AS l LEFT JOIN (SELECT 2 AS k, now() AS t) AS r ON l.k = r.k"),
        _context_with_trino_table(),
        "trino",
    )

    assert "TIMESTAMP '1970-01-01 00:00:00'" not in sql


def test_left_any_join_against_an_unaliased_cte_keeps_one_match() -> None:
    context = _context_with_trino_table()
    sql, _ = prepare_and_print_ast(
        parse_select(
            "WITH r AS (SELECT 1 AS k, 10 AS v UNION ALL SELECT 1, 20 UNION ALL SELECT 2, 30), "
            "l AS (SELECT 1 AS k UNION ALL SELECT 3) "
            "SELECT l.k, r.v FROM l LEFT ANY JOIN r ON l.k = r.k ORDER BY l.k"
        ),
        context,
        "trino",
    )

    sql, values = convert_pyformat_placeholders(sql, context.values)
    with duckdb.connect(":memory:", config={"threads": 1}) as connection:
        rows = connection.execute(sql, values).fetchall()
    assert len(rows) == 2
    assert rows[0][0] == 1 and rows[0][1] in (10, 20)
    assert rows[1] == (3, 0)


@pytest.mark.parametrize(
    ("join", "constraint", "feature_code"),
    [
        ("FULL ANY JOIN", "users.user_id = other.user_id", "TRINO_ANY_JOIN_MODE_UNSUPPORTED"),
        ("LEFT ANY JOIN", "users.user_id < other.user_id", "TRINO_ANY_JOIN_EQUI_KEYS_REQUIRED"),
        ("LEFT ANY JOIN", "users.user_id = other.properties.key", "TRINO_ANY_JOIN_EQUI_KEYS_REQUIRED"),
    ],
)
def test_rejects_unsafe_any_join_shapes(join: str, constraint: str, feature_code: str) -> None:
    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(
            parse_select(f"SELECT users.user_id FROM users {join} users AS other ON {constraint}"),
            _context_with_trino_table(),
            "trino",
        )

    assert error.value.feature_code == feature_code


@pytest.mark.parametrize(
    ("join", "expected"),
    [
        ("ALL INNER JOIN", "INNER JOIN"),
        ("LEFT ALL JOIN", "LEFT JOIN"),
        ("RIGHT ALL JOIN", "RIGHT JOIN"),
        ("FULL ALL JOIN", "FULL JOIN"),
    ],
)
def test_lowers_clickhouse_all_join_to_standard_trino_join(join: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT users.user_id FROM users {join} users AS other ON users.user_id = other.user_id"),
        _context_with_trino_table(),
        "trino",
    )

    assert f" {expected} " in sql
    assert f" {join} " not in sql


def test_removes_noop_sample_one_for_trino() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select("SELECT user_id FROM users SAMPLE 1"),
        _context_with_trino_table(),
        "trino",
    )

    assert "SAMPLE" not in sql


def test_nested_lambda_subquery_memberships_grow_linearly() -> None:
    membership = "x"
    for _ in range(15):
        membership = f"({membership} IN (SELECT true))"

    sql, _ = prepare_and_print_ast(
        parse_select(f"SELECT arrayMap(x -> {membership}, [true])"), _context_with_trino_table(), "trino"
    )

    assert len(sql) < 20_000


@pytest.mark.parametrize(
    ("query", "feature_code"),
    [
        ("SELECT user_id FROM users SAMPLE 0.5", "TRINO_SAMPLE_UNSUPPORTED"),
        (
            "SELECT arrayFilter(x -> x IN (SELECT user_id FROM users WHERE id = x), [user_id]) FROM users",
            "TRINO_LAMBDA_SUBQUERY_CORRELATED",
        ),
        (
            "SELECT arrayFilter(x -> x IN (SELECT 1), groupArray(user_id)) FROM users",
            "TRINO_LAMBDA_SUBQUERY_IN_GLOBAL_AGGREGATE",
        ),
        (
            "SELECT * FROM users PIVOT(uniq(user_id) FOR created_at IN ('2026-01-01'))",
            "TRINO_PIVOT_AGGREGATE_UNSUPPORTED",
        ),
        (
            "SELECT * FROM users UNPIVOT((value1, value2) FOR (key1, key2) IN ((user_id, id)))",
            "TRINO_UNPIVOT_SHAPE_UNSUPPORTED",
        ),
        # Inside a lambda, a qualifier that is also a column name would read that column instead of the table.
        ("SELECT arrayMap(x -> x + id, [1]) AS id FROM users AS properties", "TRINO_LAMBDA_QUALIFIER_AMBIGUOUS"),
        (
            "SELECT arrayMap(x -> concat(x, user_id), ['a']) AS user_id FROM users AS id",
            "TRINO_LAMBDA_QUALIFIER_AMBIGUOUS",
        ),
        ("SELECT arrayJoin([count()]) + count() AS x FROM users", "TRINO_ARRAY_JOIN_AGGREGATE_SHAPE_UNSUPPORTED"),
        (
            "SELECT arrayJoin([count(), count() + 1]) AS n, count() OVER () + n AS c FROM users",
            "TRINO_ARRAY_JOIN_AGGREGATE_SHAPE_UNSUPPORTED",
        ),
        ("SELECT x + 1 AS y, arrayJoin([sum(id)]) AS x FROM users", "TRINO_ARRAY_JOIN_AGGREGATE_FORWARD_REFERENCE"),
    ],
)
def test_rejects_clickhouse_query_clauses_without_safe_trino_semantics(query: str, feature_code: str) -> None:
    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")

    assert error.value.feature_code == feature_code


def test_rejects_source_ast_with_clickhouse_settings() -> None:
    query = parse_select("SELECT user_id FROM users")
    assert isinstance(query, ast.SelectQuery)
    query.settings = HogQLQuerySettings(optimize_aggregation_in_order=True)

    with pytest.raises(TrinoLoweringError) as error:
        prepare_and_print_ast(query, _context_with_trino_table(), "trino")

    assert error.value.feature_code == "TRINO_SETTINGS_UNSUPPORTED"


@pytest.mark.parametrize(
    "query",
    [
        "SELECT user_id FROM users ORDER BY created_at DESC LIMIT 2 BY user_id LIMIT 5 OFFSET 1",
        "SELECT user_id FROM users ORDER BY toStartOfDay(created_at) DESC LIMIT 2 BY user_id",
        "SELECT user_id AS id FROM users ORDER BY id DESC LIMIT 2 BY id",
        "SELECT user_id, created_at FROM users ORDER BY 2 DESC LIMIT 2 BY user_id",
        "SELECT user_id, created_at FROM users ORDER BY 2 DESC LIMIT 2 BY 1",
        "SELECT user_id AS __hogql_order_0, created_at AS __hogql_limit_by_row_0 "
        "FROM users ORDER BY toStartOfDay(created_at) DESC LIMIT 2 BY user_id",
        "SELECT a.created_at FROM users a JOIN users b ON a.user_id = b.user_id "
        "ORDER BY b.created_at DESC LIMIT 2 BY a.user_id",
        "SELECT user_id, row_number() OVER (ORDER BY created_at) AS position "
        "FROM users QUALIFY position = 1 ORDER BY created_at DESC LIMIT 3",
        "SELECT user_id, count() AS total FROM users GROUP BY user_id ORDER BY total DESC LIMIT 2 BY user_id",
        "SELECT user_id, user_id = toString(1) AS bucket, row_number() OVER (ORDER BY user_id) AS rn "
        "FROM users QUALIFY rn > 0 ORDER BY user_id = toString(true) DESC LIMIT 1",
        "SELECT user_id, user_id = toString(1) AS bucket, row_number() OVER (ORDER BY user_id) AS rn "
        "FROM users QUALIFY rn > 0 ORDER BY user_id = toString(1.0) DESC LIMIT 1",
        "SELECT properties.color FROM users ORDER BY user_id LIMIT 1 BY user_id",
        "SELECT properties.color, row_number() OVER (ORDER BY user_id) AS rn "
        "FROM users QUALIFY rn = 1 ORDER BY user_id",
    ],
)
def test_wrapper_sort_projections_preserve_output(query: str, snapshot: SnapshotAssertion) -> None:
    context = _context_with_trino_table()
    sql, node = prepare_and_print_ast(parse_select(query), context, "trino")

    assert isinstance(node, ast.SelectQuery)
    assert node.select_from is not None
    inner = node.select_from.table
    assert isinstance(inner, ast.SelectQuery)
    for expr in node.select:
        while isinstance(expr, ast.Alias):
            expr = expr.expr
        assert isinstance(expr, ast.Field)
    original = parse_select(query)
    assert isinstance(original, ast.SelectQuery)
    assert len(node.select) == len(original.select)
    assert inner.order_by is None
    assert inner.limit is None
    assert inner.limit_by is None
    assert inner.qualify is None
    assert (sql, context.values) == snapshot


@pytest.mark.parametrize(
    ("query", "feature_code"),
    [
        (
            "SELECT user_id FROM users GROUP BY user_id ORDER BY created_at LIMIT 1 BY user_id",
            "TRINO_WRAPPER_ORDER_NOT_PROJECTED",
        ),
        (
            "SELECT user_id, count() AS total FROM users GROUP BY user_id ORDER BY max(created_at) DESC LIMIT 2 BY user_id",
            "TRINO_WRAPPER_ORDER_NOT_PROJECTED",
        ),
        ("SELECT user_id FROM users ORDER BY count() LIMIT 1 BY user_id", "TRINO_WRAPPER_ORDER_NOT_PROJECTED"),
        (
            "SELECT user_id FROM users ORDER BY count() + 1 LIMIT 1 BY user_id",
            "TRINO_WRAPPER_ORDER_NOT_PROJECTED",
        ),
        ("SELECT user_id FROM users ORDER BY 2 LIMIT 1 BY user_id", "TRINO_POSITIONAL_REFERENCE_INVALID"),
        ("SELECT user_id FROM users LIMIT 1 BY 2", "TRINO_POSITIONAL_REFERENCE_INVALID"),
    ],
)
def test_wrapper_rejects_unsafe_sort_or_partition(query: str, feature_code: str) -> None:
    with pytest.raises(TrinoLoweringError, match=feature_code):
        prepare_and_print_ast(
            parse_select(query),
            _context_with_trino_table(),
            "trino",
        )


@pytest.mark.parametrize(
    ("expression", "group_by"),
    [
        ("properties.color", None),
        ("toStartOfMonth(toTimeZone(created_at, 'UTC'))", None),
        ("notEmpty(properties.color)", None),
        ("concat(user_id, 'suffix')", None),
        pytest.param("2", "dimension", id="integer_alias"),
        pytest.param("0", "dimension", id="zero_alias"),
    ],
)
def test_grouping_reuses_projected_expression(
    expression: str, group_by: str | None, snapshot: SnapshotAssertion
) -> None:
    context = _context_with_trino_table()
    sql, node = prepare_and_print_ast(
        parse_select(f"SELECT {expression} AS dimension, count() FROM users GROUP BY {group_by or expression}"),
        context,
        "trino",
    )

    assert isinstance(node, ast.SelectQuery)
    assert node.group_by is not None
    assert len(node.group_by) == 1
    assert isinstance(node.group_by[0], ast.PositionalRef)
    assert node.group_by[0].index == 1
    assert (sql, context.values) == snapshot


@pytest.mark.parametrize(
    "query",
    [
        pytest.param(
            "SELECT coalesce(nullIf(user_id, ''), 'none') AS org, count() FROM users GROUP BY org HAVING org NOT IN ('', 'a')",
            id="having_on_grouped_alias",
        ),
        pytest.param(
            "SELECT concat(splitByChar('/', user_id)[1], '-') AS id, splitByChar('/', user_id)[1] AS org FROM users GROUP BY id, org",
            id="projection_contains_grouped_expression",
        ),
        pytest.param(
            "SELECT if(user_id = 'a', 'x', 'y') AS bucket, count() FROM users GROUP BY bucket ORDER BY if(user_id = 'a', 'x', 'y')",
            id="order_by_grouped_expression",
        ),
        pytest.param(
            "SELECT parseDateTimeBestEffort(user_id) AS day, count() FROM users GROUP BY day HAVING count() > 1 AND day > now()",
            id="function_owned_string_arguments",
        ),
    ],
)
def test_string_constants_print_as_literals_so_repeated_expressions_match(query: str) -> None:
    context = _context_with_trino_table()
    sql, _ = prepare_and_print_ast(parse_select(query), context, "trino")

    assert context.values == {}
    assert "%(" not in sql


@pytest.mark.parametrize(
    ("value", "printed", "bound"),
    [
        pytest.param("x' OR '1'='1", "'x'' OR ''1''=''1'", [], id="quote_is_doubled"),
        pytest.param("a\\'b", "'a\\''b'", [], id="backslash_is_not_an_escape"),
        pytest.param("a\0b", "%(hogql_val_0)s", ["a\0b"], id="nul_stays_bound"),
    ],
)
def test_string_constant_prints_as_one_trino_literal(value: str, printed: str, bound: list[str]) -> None:
    context = _context_with_trino_table()
    query = parse_select("SELECT user_id = {value} FROM users", placeholders={"value": ast.Constant(value=value)})
    sql, _ = prepare_and_print_ast(query, context, "trino")

    assert f'("users"."user_id" = {printed})' in sql
    assert list(context.values.values()) == bound


def test_lowered_property_timestamp_is_not_constant(snapshot: SnapshotAssertion) -> None:
    context = _context_with_trino_table()
    sql, node = prepare_and_print_ast(parse_select("SELECT toDateTime(properties.cutoff) FROM users"), context, "trino")

    assert isinstance(node, ast.SelectQuery)
    expr = node.select[0]
    assert isinstance(expr, ast.Call)
    argument = expr.args[0]
    while isinstance(argument, ast.Alias):
        argument = argument.expr
    assert isinstance(argument, ast.PropertyAccess)
    assert not is_time_or_interval_constant(expr)
    assert (sql, context.values) == snapshot


@pytest.mark.parametrize(
    "query",
    [
        "SELECT a.user_id FROM users a JOIN users b ON a.user_id = b.user_id GROUP BY b.user_id",
        "SELECT user_id AS id FROM users GROUP BY concat(id, 'suffix')",
        "SELECT properties.color, count() FROM users GROUP BY properties.shape",
        "SELECT user_id, count() FROM users GROUP BY ROLLUP(user_id)",
        "SELECT 2, count() FROM users GROUP BY 2",
        "SELECT user_id = toString(1) AS bucket, count() FROM users GROUP BY user_id = toString(true)",
    ],
)
def test_grouping_does_not_replace_different_or_nested_expressions(query: str, snapshot: SnapshotAssertion) -> None:
    context = _context_with_trino_table()
    sql, node = prepare_and_print_ast(parse_select(query), context, "trino")

    assert isinstance(node, ast.SelectQuery)
    assert node.group_by is not None
    assert not isinstance(node.group_by[0], ast.PositionalRef)
    assert (sql, context.values) == snapshot


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("WITH items AS (SELECT ['a'] AS xs) SELECT empty(xs) FROM items", 'cardinality("items"."xs")'),
        ("WITH items AS (SELECT ['a'] AS xs) SELECT xs != '[]' FROM items", 'cardinality("items"."xs")'),
        (
            "WITH items AS (SELECT JSONExtractArrayRaw(properties, 'items') AS xs FROM users) SELECT empty(xs) FROM items",
            'cardinality("items"."xs")',
        ),
        (
            "WITH items AS (SELECT [1, 2] AS xs) SELECT arrayFirst(x -> x > 1, xs) FROM items",
            'coalesce(element_at(filter("items"."xs", "x" -> ("x" > 1)), 1), 0)',
        ),
        (
            "WITH items AS (SELECT [1, 2] AS xs) SELECT arrayMap(x -> intDiv(x, 2), xs) FROM items",
            'transform("items"."xs", "x" -> (CAST("x" AS BIGINT) / CAST(2 AS BIGINT)))',
        ),
        (
            "WITH items AS (SELECT tuple(1, 'a') AS pair) SELECT intDiv(pair.1, 2) FROM items",
            '(CAST(("items"."pair")[1] AS BIGINT) / CAST(2 AS BIGINT))',
        ),
        (
            "WITH items(xs, flag) AS (SELECT [1] AS flag, true AS xs UNION ALL SELECT [2], false)"
            " SELECT arrayFirst(x -> x > 0, xs) FROM items",
            'filter("items"."xs", "x" -> ("x" > 0))',
        ),
    ],
)
def test_preserves_array_types_across_cte_boundaries(query: str, expected: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")

    assert expected in sql


def test_union_keeps_common_ctes_in_scope_for_every_branch() -> None:
    sql, _ = prepare_and_print_ast(
        parse_select(
            "WITH source AS (SELECT user_id FROM users) SELECT user_id FROM source UNION ALL SELECT user_id FROM source"
        ),
        _context_with_trino_table(),
        "trino",
    )

    assert sql.startswith('WITH "source" AS (')
    assert sql.count('FROM "source"') == 2
    assert ") UNION ALL (" in sql


@pytest.mark.parametrize(
    "expression",
    [
        "ifNotFinite(1.0, 0.0)",
        "medianExactWeighted(3, 2)",
        "medianExactWeightedIf(3, 2, true)",
        "quantilesIf(0.25, 0.75)(3, true)",
    ],
)
@pytest.mark.parametrize("dialect", ["clickhouse", "hogql", "trino"])
def test_trino_signatures_do_not_change_other_dialect_validation(expression: str, dialect: HogQLDialect) -> None:
    context = _context_with_trino_table()
    context.team_id = 1
    query = parse_select(f"SELECT {expression}")
    if dialect == "trino":
        sql, _ = prepare_and_print_ast(query, context, dialect)
        assert sql
    else:
        with pytest.raises(QueryError, match="expects"):
            print_prepared_ast(resolve_types(query, context, dialect), context, dialect)


@pytest.mark.parametrize(
    "query, expected",
    [
        (
            "SELECT name, count() FROM (SELECT 'a' AS name, 1 AS id UNION ALL SELECT 'b', 2 UNION ALL SELECT 'a', 3) "
            "GROUP BY name ORDER BY name",
            [("a", 2), ("b", 1)],
        ),
        (
            "SELECT id FROM (SELECT 1 AS id UNION ALL SELECT 1 + 1 UNION ALL SELECT NULL) ORDER BY id NULLS LAST",
            [(1,), (2,), (None,)],
        ),
    ],
)
def test_lowers_constant_row_unions_to_one_values_list(query: str, expected: list[tuple[object, ...]]) -> None:
    # Trino plans every UNION ALL branch below a repartitioning exchange as its own stage.
    context = _context_with_trino_table()
    sql, _ = prepare_and_print_ast(parse_select(query), context, "trino")
    assert "UNION" not in sql
    assert "VALUES" in sql
    sql, values = convert_pyformat_placeholders(sql, context.values)
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(sql, values).fetchall() == expected


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 'a' AS user_id UNION ALL SELECT user_id FROM users",
        "SELECT tuple(1, 2) AS t UNION ALL SELECT tuple(3, 4)",
        "SELECT first_value(1) AS x UNION ALL SELECT 2",
    ],
)
def test_keeps_union_when_a_branch_is_not_a_constant_row(query: str) -> None:
    sql, _ = prepare_and_print_ast(parse_select(query), _context_with_trino_table(), "trino")
    assert "UNION ALL" in sql
    assert "VALUES" not in sql


@pytest.mark.parametrize(
    ("query", "expected_rows", "expected_bare_bounds"),
    [
        ("SELECT count() FROM events WHERE toDate(timestamp) BETWEEN '2026-01-01' AND '2026-01-31'", 2, 2),
        ("SELECT count() FROM events WHERE toStartOfMonth(timestamp) = '2026-01-01'", 2, 2),
        ("SELECT count() FROM events WHERE toStartOfDay(timestamp) < '2026-01-01 00:00:00'", 1, 1),
        ("SELECT count() FROM events WHERE '2026-02-01' <= toDate(timestamp)", 1, 1),
        (
            "SELECT count() FROM events WHERE dateTrunc('hour', timestamp) >= toDateTime('2026-01-31 23:00:00') "
            "AND event = 'x'",
            2,
            1,
        ),
        ("SELECT count() FROM events WHERE toDate(timestamp) = (toDate('2026-01-01') AS cutoff)", 1, 2),
        (
            "SELECT count() FROM events "
            "WHERE toDate(timestamp) BETWEEN (toDate('2026-01-01') AS low) AND (toDate('2026-01-31') AS high)",
            2,
            2,
        ),
        ("SELECT count() FROM (SELECT toDate(timestamp) AS day FROM events WHERE day = '2026-01-31')", 1, 2),
        ("WITH '2026-02-01' AS cutoff SELECT count() FROM events WHERE toDate(timestamp) >= cutoff", 1, 1),
        ("SELECT count() FROM events WHERE toDate(timestamp) >= toDate(event)", None, 0),
        ("SELECT count() FROM events WHERE toDate(timestamp) >= toDate(now() - toIntervalDay(rand() % 9000))", None, 0),
    ],
)
def test_truncated_events_timestamp_filter_adds_a_prunable_range_without_dropping_rows(
    query: str, expected_rows: int | None, expected_bare_bounds: int
) -> None:
    context = HogQLContext(
        database=Database(include_posthog_tables=True),
        modifiers=_trino_modifiers(),
        enable_select_queries=True,
        trino_table_locators={"events": ("tenant", "posthog", "events")},
    )

    sql, _ = prepare_and_print_ast(parse_select(query), context, "trino")

    assert len(re.findall(r'\("tenant"\."posthog"\."events"\."timestamp" (?:>=|<) ', sql)) == expected_bare_bounds
    if expected_rows is None:
        return
    sql, values = convert_pyformat_placeholders(sql, context.values)
    with duckdb.connect(":memory:") as connection:
        connection.execute("ATTACH ':memory:' AS tenant")
        connection.execute("CREATE SCHEMA tenant.posthog")
        connection.execute('CREATE TABLE tenant.posthog.events ("timestamp" TIMESTAMP, event VARCHAR)')
        connection.execute(
            "INSERT INTO tenant.posthog.events VALUES "
            "('2025-12-31 23:59:59.999', 'x'), ('2026-01-01 00:00:00', 'x'), "
            "('2026-01-31 23:59:59.999', 'x'), ('2026-02-01 00:00:00', 'x')"
        )
        assert connection.execute(sql, values).fetchone() == (expected_rows,)
