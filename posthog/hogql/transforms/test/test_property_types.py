import re
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

import pytest
from posthog.test.base import (
    BaseTest,
    ClickhouseTestMixin,
    NewEventsSchemaSnapshotExtension,
    _create_event,
    cleanup_materialized_columns,
    flush_persons_and_events,
    get_indexes_from_explain,
    materialized,
)
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from clickhouse_driver.errors import ServerException
from hypothesis import (
    HealthCheck,
    example,
    given,
    settings as hypothesis_settings,
    strategies as st,
)
from hypothesis.extra.django import TestCase as HypothesisDjangoTestCase
from parameterized import parameterized

from posthog.schema import HogQLQueryModifiers, MaterializationMode

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import TableNode
from posthog.hogql.database.schema.events_with_flag_calls import EVENTS_WITH_FLAG_CALLS_TABLE, EventsWithFlagCallsTable
from posthog.hogql.errors import QueryError
from posthog.hogql.escape_sql import escape_hogql_string
from posthog.hogql.functions.clickhouse.json import JSON_FUNCTIONS
from posthog.hogql.functions.udfs import JSON_DROP_KEYS_CLICKHOUSE_NAME
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.property import property_to_expr
from posthog.hogql.property_access_types import RestrictedProperty
from posthog.hogql.property_metadata import PropertyMetadata
from posthog.hogql.property_planner import (
    PropertyComparisonPlan,
    PropertyLiteralConversion,
    PropertyMinmaxBlocker,
    PropertySourceKind,
    plan_property_comparison,
)
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.resolver import resolve_types
from posthog.hogql.test.utils import json_dynamic_read_sql, native_stored_document, pretty_print_in_tests
from posthog.hogql.transforms.property_types import PropertySwapper, build_property_swapper
from posthog.hogql.type_system import ComparisonCompatibility

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.events_json import EVENTS_JSON_DATA_TABLE, TEMPORARY_PROPERTIES_JSON_TYPE
from posthog.clickhouse.query_tagging import AccessMethod, Product, tags_context
from posthog.errors import ExposedCHQueryError
from posthog.models import Team
from posthog.models.event.new_events_schema import EVENTS_TABLE_WHOLE_PROPERTIES_FLAG
from posthog.models.event.sql import EVENTS_DATA_TABLE, EVENTS_PROPERTIES_JSON_TYPE, PERSON_PROPERTIES_JSON_TYPE
from posthog.models.group.util import create_group
from posthog.models.property.util import get_property_string_expr
from posthog.property_columns import TableColumn
from posthog.schema_enums import PropertyGroupsMode
from posthog.test.test_utils import create_group_type_mapping_without_created_at

from products.data_tools.backend.models.join import DataWarehouseJoin
from products.event_definitions.backend.models import PropertyDefinition
from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable


@dataclass
class FakeMaterializedColumn:
    name: str
    is_nullable: bool
    type: str
    has_minmax_index: bool = False
    has_bloom_filter_index: bool = False
    has_ngram_lower_index: bool = False
    has_bloom_filter_lower_index: bool = False


def _normalize_snapshot_sql(sql: str) -> str:
    return "\n".join(line.rstrip() for line in sql.splitlines())


QUERY_API_ROUTE = "api/environments/<team_id>/query/"


class _NewEventsSchemaArraySubcolumnsHelpers:
    def _context(
        self,
        use_new_events_schema: bool | None = None,
        event_properties: dict[str, dict[str, str | None]] | None = None,
    ) -> HogQLContext:
        team = Team(id=1, project_id=1)
        context = HogQLContext(
            team_id=team.id,
            team=team,
            enable_select_queries=True,
            use_new_events_schema=use_new_events_schema,
        )
        context.database = Database()
        context.restricted_properties = set()
        if event_properties is not None:
            context.property_metadata = PropertyMetadata(event_properties=event_properties)
        context.property_swapper = PropertySwapper("UTC", event_properties or {}, {}, {}, context, True)
        return context

    def _print_select(
        self,
        select: str,
        use_new_events_schema: bool | None = None,
        restricted_properties: set[RestrictedProperty] | None = None,
        property_groups_mode: PropertyGroupsMode | None = None,
        event_properties: dict[str, dict[str, str | None]] | None = None,
        settings: HogQLGlobalSettings | None = None,
    ) -> str:
        expr = parse_select(select)
        context = self._context(use_new_events_schema, event_properties)
        if restricted_properties is not None:
            context.restricted_properties = restricted_properties
        if property_groups_mode is not None:
            context.modifiers.propertyGroupsMode = property_groups_mode
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            query, _ = prepare_and_print_ast(
                expr,
                context,
                "clickhouse",
                settings=settings,
            )
        return pretty_print_in_tests(query, 1)

    def _plan_where_comparison(self, select: str) -> PropertyComparisonPlan:
        expr = parse_select(select)
        context = self._context()
        resolved = cast(ast.SelectQuery, resolve_types(expr, context, dialect="clickhouse"))
        comparison = cast(ast.CompareOperation, resolved.where)
        plan = plan_property_comparison(comparison, context)
        assert plan is not None
        return plan


@override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
class TestNewEventsSchemaArraySubcolumns(_NewEventsSchemaArraySubcolumnsHelpers, SimpleTestCase):
    @parameterized.expand(
        [
            ("extract", "JSONExtractString(properties, '')"),
            ("has", "JSONHas(properties, '')"),
            ("property", "properties['']"),
            ("numeric", "toFloat(properties[''])"),
            ("person", "JSONExtract(poe.properties, '', 'String')"),
            ("wrapped", "JSONExtractString(toString(properties), '')"),
        ]
    )
    def test_empty_property_keys_do_not_print_empty_identifiers(self, _name: str, expression: str) -> None:
        printed = self._print_select(f"SELECT {expression} AS value FROM events")
        assert ".``" not in printed
        assert "getSubcolumn(" in printed

    def test_json_function_rewrites_ignore_property_metadata(self) -> None:
        printed = self._print_select(
            "SELECT JSONExtractRaw(properties, 'value') AS value FROM events",
            event_properties={"value": {"type": "Numeric"}},
        )
        assert "events.properties.value" in printed
        assert "accurateCastOrNull" not in printed
        assert "JSONExtractKeysAndValuesRaw(events.properties)" not in printed

    @parameterized.expand(
        [
            ("float", "JSONExtractFloat(properties, 'value')"),
            ("typed", "JSONExtract(properties, 'value', 'Nullable(Float64)')"),
        ]
    )
    def test_float_json_functions_do_not_serialize_the_path(self, _name: str, expression: str) -> None:
        printed = self._print_select(f"SELECT {expression} AS value FROM events")
        assert "events.properties.value" in printed
        assert "toJSONString" not in printed
        assert "JSONExtract" not in printed

    @parameterized.expand(
        [
            (name, f"{name}(properties, 'value')")
            for name in (
                "JSONLength",
                "JSONType",
                "JSONExtractKeys",
                "JSONExtractArrayRaw",
                "JSONExtractKeysAndValuesRaw",
            )
        ]
        + [
            ("typed_pairs", "JSONExtractKeysAndValues(properties, 'value', 'String')"),
            ("has_on_document_text", "JSONHas(toString(properties), 'value')"),
            ("has_as_grouping_key", "JSONHas(properties, 'value')", " GROUP BY value"),
        ]
    )
    def test_json_functions_read_only_the_requested_property(
        self, _name: str, expression: str, grouping: str = ""
    ) -> None:
        printed = self._print_select(f"SELECT {expression} AS value FROM events{grouping}")
        assert "events.properties.value" in printed
        assert "JSONExtractKeysAndValuesRaw(events.properties)" not in printed
        assert "events.temporary_properties" not in printed

    @parameterized.expand(
        [
            ("equals", "(properties.value AS kept) = 'a'", True),
            ("active_flags", "(properties.$active_feature_flags AS kept) = 'a'", True),
            ("has", "JSONHas(properties AS kept, 'value')", True),
            ("has_flag", "JSONHas(properties AS kept, '$feature/flag')", True),
            ("extract_flag", "JSONExtractString(properties AS kept, '$feature/flag')", True),
            ("json_value_temporary", "JSON_VALUE(properties AS kept, '$.\"$set\".email')", True),
            ("has_on_aliased_text", "JSONHas(toString(properties) AS kept, 'value')", True),
            ("extract_on_aliased_text", "JSONExtractString(toString(properties) AS kept, 'value')", True),
            ("bracket_key", "(properties AS kept)['value']", True),
            ("tuple_index", "(properties AS kept).1", True),
            ("legacy_has", "JSONHas(properties AS kept, 'value')", False),
            ("session_id", "($session_id AS kept) = '00000000-0000-0000-0000-000000000000'", True),
            ("legacy_session_id", "($session_id AS kept) = '00000000-0000-0000-0000-000000000000'", False),
            (
                "timezone_in_where",
                "(toTimeZone(timestamp, 'UTC') AS kept) >= '2000-01-01'",
                True,
                "SELECT 1 FROM events WHERE {} AND toString(kept) != ''",
            ),
        ]
    )
    def test_rewrites_keep_an_alias_written_on_their_operand(
        self,
        _name: str,
        expression: str,
        use_new_events_schema: bool,
        query: str = "SELECT {} AS result, kept FROM events",
    ) -> None:
        printed = self._print_select(
            query.format(expression),
            use_new_events_schema=use_new_events_schema,
            property_groups_mode=PropertyGroupsMode.OPTIMIZED,
        )
        assert " AS kept" in printed

    def test_json_string_functions_ignore_property_metadata(self) -> None:
        context = self._context(use_new_events_schema=True, event_properties={"value": {"type": "Numeric"}})
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(
                parse_select("SELECT JSONExtractString(toString(properties), 'value') AS value FROM events"),
                context,
                "clickhouse",
            )
        assert "events.properties.value" in printed
        assert "accurateCastOrNull(events.properties.value, 'Float64')" not in printed
        assert "JSONExtractKeysAndValuesRaw(events.properties)" not in printed

    def test_json_functions_keep_nested_property_restrictions(self) -> None:
        printed = self._print_select(
            "SELECT JSONLength(properties, 'value'), JSONExtractKeys(properties, 'value'), "
            "JSONExtractString(properties, 'value', 'secret') FROM events",
            restricted_properties={
                RestrictedProperty(name="value.secret", property_type=PropertyDefinition.Type.EVENT)
            },
        )
        assert "JSONDropKeys" in printed
        assert "events.properties.value" not in printed

    @parameterized.expand(
        [
            (f"{conversion}_{windowed}", conversion, windowed)
            for conversion in ("toFloat", "toInt")
            for windowed in (False, True)
        ]
    )
    def test_grouped_numeric_conversion_reads_the_group_key(self, _name: str, conversion: str, windowed: bool) -> None:
        value = f"{conversion}(properties.value)"
        if windowed:
            value = f"sum({value}) OVER ()"
        printed = self._print_select(f"SELECT {value}, count() FROM events GROUP BY properties.value")
        assert f"accurateCastOrNull({json_dynamic_read_sql('events.properties', ['value'])}," in printed

    def test_grouped_comparisons_preserve_group_key_and_scan_optimizations(self) -> None:
        printed = self._print_select(
            "SELECT toString(properties.value) AS value, "
            "if(toString(properties.value) = 'ready', 1, 0), countIf(properties.value = 'ready') "
            "FROM events WHERE properties.value = 'ready' GROUP BY value"
        )
        value = json_dynamic_read_sql("events.properties", ["value"])
        assert printed.count(f"toString({value})") == 2
        assert printed.count(f"equals({value},") == 2

    def test_nested_aggregate_keeps_direct_numeric_reads(self) -> None:
        printed = self._print_select(
            "SELECT properties.value, sum(sum(toFloat(properties.value))) OVER () "
            "FROM events WHERE toFloat(properties.value) > 0 GROUP BY properties.value"
        )
        assert printed.count("accurateCastOrNull(events.properties.value,") == 2

    @parameterized.expand(
        [
            ("dynamic", "properties.value = '5'", "CAST(events.properties.value, 'Nullable(String)')"),
            ("declared", "properties.$browser IN ('Chrome', 'Firefox')", "in(events.properties.`$browser`, tuple("),
            (
                "person",
                "poe.properties.$session_id = '5'",
                "CAST(events.person_properties.`$session_id`, 'Nullable(String)')",
            ),
            ("to_string", "toString(properties.value) = '5'", "CAST(events.properties.value, 'Nullable(String)')"),
        ]
    )
    def test_native_string_predicates_expose_subcolumns(self, _name: str, predicate: str, expected: str) -> None:
        select = f"SELECT count() FROM events WHERE {predicate}"
        native = self._print_select(select)
        assert expected in native
        assert "toJSONString" not in native

        legacy = self._print_select(select, use_new_events_schema=False)
        assert expected not in legacy

        restricted = self._print_select(
            select,
            restricted_properties={
                RestrictedProperty(name="value", property_type=PropertyDefinition.Type.EVENT),
                RestrictedProperty(name="$browser", property_type=PropertyDefinition.Type.EVENT),
                RestrictedProperty(name="$session_id", property_type=PropertyDefinition.Type.PERSON),
            },
        )
        assert expected not in restricted
        assert "events.properties" not in restricted
        assert "events.person_properties" not in restricted

    @parameterized.expand(
        [
            ("aliased", "SELECT s.properties.amount = 'seven' FROM (SELECT properties FROM events) AS s"),
            (
                "nested",
                "SELECT t.properties.amount = 'seven' FROM (SELECT * FROM (SELECT properties FROM events) AS s) AS t",
            ),
            ("unaliased", "SELECT properties.amount = 'seven' FROM (SELECT properties FROM events)"),
            (
                "union",
                "SELECT s.properties.amount = 'seven' "
                "FROM (SELECT properties FROM events UNION ALL SELECT properties FROM events) AS s",
            ),
            (
                "cte",
                "WITH docs AS (SELECT properties FROM events) SELECT docs.properties.amount = 'seven' FROM docs",
            ),
        ]
    )
    def test_property_read_from_a_user_document_subquery_stays_a_string(self, _name: str, select: str) -> None:
        for use_new_events_schema in (False, True):
            printed = self._print_select(
                select, use_new_events_schema=use_new_events_schema, event_properties={"amount": {"type": "Numeric"}}
            )
            assert "accurateCastOrNull" not in printed, printed
            assert "JSONExtractRaw(" in printed

    def test_property_converted_inside_a_user_subquery_is_not_converted_again(self) -> None:
        printed = self._print_select(
            "SELECT s.amount = 7 FROM (SELECT properties.amount AS amount FROM events) AS s",
            use_new_events_schema=False,
            event_properties={"amount": {"type": "Numeric"}},
        )
        assert printed.count("accurateCastOrNull") == 1
        assert "ifNull(equals(s.amount, 7), 0)" in printed

    def test_native_string_predicate_inside_an_unaliased_column(self) -> None:
        native = self._print_select("SELECT countIf(properties.value = '5') FROM events")
        assert (
            "countIf(ifNull(equals(CAST(events.properties.value, 'Nullable(String)'), %(hogql_val_0)s), 0))" in native
        )

    def test_boolean_text_comparison_keeps_user_written_cast(self) -> None:
        context = self._context(use_new_events_schema=True, event_properties={"opted_in": {"type": "Boolean"}})
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(
                parse_select("SELECT toBool(toString(properties.opted_in)) = 'pending' FROM events"),
                context,
                "clickhouse",
            )
        assert "CAST(events.properties.opted_in, 'Nullable(String)')" not in printed
        assert (
            "accurateCastOrNull(toString(accurateCastOrNull(transform(toString(events.properties.opted_in)" in printed
        )

    @parameterized.expand([("$active_feature_flags",), ("$exception_types",)])
    def test_property_comparison_planner_does_not_depend_on_json_storage_type(self, property_name: str) -> None:
        plan = self._plan_where_comparison(f"select count() from events where properties.{property_name} = 'TypeError'")

        assert plan.access.source.kind == PropertySourceKind.JSON
        dynamic_plan = self._plan_where_comparison(
            "select count() from events where properties.custom_array = 'TypeError'"
        )
        assert plan.access.source.is_nullable is True
        assert plan.access.source.physical_type == dynamic_plan.access.source.physical_type
        assert plan.access.source.has_bloom_filter_index is False

    def test_negative_multi_icontains_array_property_stays_optimized(self) -> None:
        where = property_to_expr(
            {
                "type": "event",
                "key": "$exception_types",
                "value": ["TypeError", "ValueError"],
                "operator": "not_icontains_multi",
            },
            team=Team(id=1, project_id=1),
            scope="event",
        )
        select = cast(ast.SelectQuery, parse_select("select count() from events"))
        select.where = where
        context = self._context()
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            query, _ = prepare_and_print_ast(select, context, "clickhouse")
        printed = pretty_print_in_tests(query, 1)

        # Wrapping the search call in ifNull hides the bare multiSearchAnyCaseInsensitive call from the
        # array optimizer, which then falls back to multiSearchAnyCaseInsensitive(toString(…)) over the
        # array serialized to JSON text instead of an element-wise arrayExists scan.
        assert "arrayExists" in printed, printed
        assert "events.properties.`$exception_types`" in printed, printed
        assert "toString(events.properties.`$exception_types`)" not in printed, printed
        # The missing-property branch must resolve to empty(column), not isNull(toJSONString(column)),
        # or every row pays to serialize the array just to null-check it.
        assert "toJSONString" not in printed, printed

    @parameterized.expand(
        [
            (
                "legacy_reads_flags_as_stored",
                "SELECT properties.$feature_flags, properties.$feature_flags.checkout, "
                "JSONHas(properties, '$feature_flags', 'checkout'), JSONHas(properties, '$feature/secret') FROM events",
                False,
                {RestrictedProperty(name="$feature/secret", property_type=PropertyDefinition.Type.EVENT)},
                PropertyGroupsMode.OPTIMIZED,
                (
                    "JSONExtractRaw(events.properties, ",
                    f"JSONHas(if(empty(events.properties), '', {JSON_DROP_KEYS_CLICKHOUSE_NAME}(",
                ),
                ("properties_group_feature_flags", "mapFilter("),
            ),
            (
                "native",
                "SELECT properties.`$feature/checkout`, properties.$active_feature_flags, "
                "JSONHas(properties, '$feature/checkout') FROM events",
                True,
                None,
                None,
                ("events.properties.`$feature_flags`", "mapFilter("),
                ("events.properties.`$feature/checkout`",),
            ),
            (
                "raw_active_flags",
                "SELECT JSONExtractRaw(properties, '$active_feature_flags') FROM events",
                True,
                None,
                None,
                ("events.properties.`$feature_flags`", "mapFilter("),
                ("events.properties.`$active_feature_flags`", "events._active_feature_flags"),
            ),
            (
                "json_path_function_reads_document",
                "SELECT JSON_VALUE(properties, '$feature_flags') FROM events",
                True,
                None,
                None,
                ("JSON_VALUE(", "JSONExtractKeysAndValuesRaw("),
                ("mapApply(",),
            ),
            (
                "native_restricted",
                "SELECT properties.$feature_flags, properties.$active_feature_flags, "
                "JSONHas(properties, '$feature_flags', 'secret') FROM events",
                True,
                {RestrictedProperty(name="$feature/secret", property_type=PropertyDefinition.Type.EVENT)},
                None,
                ("mapFilter(", "and(", "_sensitive)s"),
                ("has(events.properties.`$feature_flags`",),
            ),
            (
                "restricted_active",
                "SELECT count() FROM events WHERE properties.$active_feature_flags = 'checkout'",
                True,
                {RestrictedProperty(name="$active_feature_flags", property_type=PropertyDefinition.Type.EVENT)},
                None,
                ("ifNull(equals(NULL, %(hogql_val_0)s), 0)",),
                ("events.properties.`$feature_flags`",),
            ),
            (
                "restricted_map",
                "SELECT properties.$active_feature_flags, properties.`$feature/checkout`, "
                "toJSONString(properties.$feature_flags), JSONHas(properties, '$active_feature_flags') FROM events "
                "WHERE properties.`$feature/checkout` = 'true'",
                True,
                {RestrictedProperty(name="$feature_flags", property_type=PropertyDefinition.Type.EVENT)},
                None,
                ("SELECT NULL AS `$active_feature_flags`, NULL AS `$feature/checkout`, NULL, 0 ",),
                ("events.properties.`$feature_flags`",),
            ),
            (
                "restricted_flag_filter",
                "SELECT count() FROM events WHERE properties.$feature_flags.secret = 'on' "
                "OR properties.`$feature/secret` NOT IN ('off')",
                True,
                {RestrictedProperty(name="$feature/secret", property_type=PropertyDefinition.Type.EVENT)},
                None,
                ("ifNull(equals(NULL, %(hogql_val_0)s), 0)", "ifNull(notIn(NULL, %(hogql_val_1)s), 1)"),
                ("events.properties.`$feature_flags`",),
            ),
            (
                "restricted_map_document",
                "SELECT properties FROM events",
                True,
                {RestrictedProperty(name="$feature_flags", property_type=PropertyDefinition.Type.EVENT)},
                None,
                ("JSONExtractKeysAndValuesRaw(", f"{JSON_DROP_KEYS_CLICKHOUSE_NAME}("),
                ("concat('$feature/', key)", "'\"$active_feature_flags\":'", f"'', {JSON_DROP_KEYS_CLICKHOUSE_NAME}("),
            ),
            (
                "dynamic_restricted",
                "SELECT properties, JSONHas(properties, '$feature_flags', concat('sec', 'ret')) FROM events",
                True,
                {RestrictedProperty(name="$feature/secret", property_type=PropertyDefinition.Type.EVENT)},
                None,
                (
                    "mapFilter((key, value) -> not(has(",
                    "'\"$active_feature_flags\":'",
                    f"{JSON_DROP_KEYS_CLICKHOUSE_NAME}(",
                ),
                ("'{\"$feature_flags\":'", f"'', {JSON_DROP_KEYS_CLICKHOUSE_NAME}("),
            ),
            (
                "restricted_document_under_to_json_string",
                "SELECT toJSONString(if(1, properties, properties)) FROM events",
                True,
                {RestrictedProperty(name="$feature/secret", property_type=PropertyDefinition.Type.EVENT)},
                None,
                (
                    "mapFilter((key, value) -> not(has(",
                    "'\"$active_feature_flags\":'",
                    f"{JSON_DROP_KEYS_CLICKHOUSE_NAME}(",
                ),
                ("JSONMergePatch(", f"'', {JSON_DROP_KEYS_CLICKHOUSE_NAME}("),
            ),
            (
                "whole_document_adds_temporary_keys",
                "SELECT properties, toString(properties) FROM events",
                True,
                None,
                None,
                ("toJSONString(events.temporary_properties)",),
                (),
            ),
        ]
    )
    def test_feature_flag_property_compatibility_uses_the_schema_backed_map(
        self,
        _name: str,
        select: str,
        use_new_events_schema: bool,
        restricted_properties: set[RestrictedProperty] | None,
        property_groups_mode: PropertyGroupsMode | None,
        expected_fragments: tuple[str, ...],
        unexpected_fragments: tuple[str, ...],
    ) -> None:
        printed = self._print_select(
            select,
            use_new_events_schema=use_new_events_schema,
            restricted_properties=restricted_properties,
            property_groups_mode=property_groups_mode,
        )

        for fragment in expected_fragments:
            assert fragment in printed, printed
        for fragment in unexpected_fragments:
            assert fragment not in printed, printed

    @parameterized.expand(
        [
            ("active_direct", "properties.$active_feature_flags = 'checkout'", {".key_checkout"}),
            ("active_alias", "flags = 'checkout'", {".key_checkout"}),
            (
                "compare",
                "properties.`$feature/checkout` = 'a' AND properties.`$feature/checkout` != 'true'",
                {".key_checkout"},
            ),
            (
                "compare_set",
                "properties.`$feature/checkout` IN ('a', 'b') AND properties.$feature_flags.checkout NOT IN ('c')",
                {".key_checkout"},
            ),
            ("compare_empty", "properties.`$feature/checkout` = ''", {".keys", ".key_checkout"}),
            ("value", "properties.`$feature/checkout` IS NOT NULL", {".keys", ".key_checkout"}),
            ("json_text", "JSONExtractRaw(properties, '$feature/checkout') = 'true'", {".keys", ".key_checkout"}),
            ("presence", "JSONHas(properties, '$feature/checkout')", {".keys"}),
            ("presence_on_document_text", "JSONHas(toString(properties), '$feature/checkout')", {".keys"}),
            ("nested_presence", "JSONHas(properties, '$feature_flags', 'checkout', 'a')", {".key_checkout"}),
            # Without HogQL's settings the query may run with transform_null_in off, where `IN` keeps NULL.
            (
                "set_without_hogql_settings",
                "properties.`$feature/checkout` IN ('a', 'b')",
                {".keys", ".key_checkout"},
                False,
            ),
        ]
    )
    def test_one_flag_filter_reads_only_its_map_subcolumns(
        self, _name: str, where_clause: str, subcolumns: set[str], hogql_settings: bool = True
    ) -> None:
        printed = self._print_select(
            f"SELECT properties.$active_feature_flags AS flags, count() FROM events WHERE {where_clause}",
            use_new_events_schema=True,
            settings=HogQLGlobalSettings() if hogql_settings else None,
        )
        where = printed.split("WHERE", 1)[1]

        # An empty match is the whole map, which a function reads for every flag of every row.
        assert set(re.findall(r"`\$feature_flags`(\.\w+)?", where)) == subcolumns, printed

    @parameterized.expand(
        [
            ("in", "properties.$active_feature_flags IN ('checkout', 'variant')", "in(key, tuple("),
            ("not_in", "properties.$active_feature_flags NOT IN ('checkout')", "not(mapExists("),
            ("ilike", "properties.$active_feature_flags ILIKE 'check%'", "ilike(key, %(hogql_val_"),
            (
                "multi_search",
                "multiSearchAnyCaseInsensitive(properties.$active_feature_flags, ['check']) > 0",
                "multiSearchAnyCaseInsensitive(key, [%(hogql_val_",
            ),
        ]
    )
    def test_active_feature_flag_operator_families_scan_the_map_once(
        self, _name: str, where_clause: str, expected_fragment: str
    ) -> None:
        printed = self._print_select(f"SELECT count() FROM events WHERE {where_clause}", use_new_events_schema=True)
        where = printed.split("WHERE", 1)[1]

        assert "mapExists((key, value) -> and(" in where, printed
        assert expected_fragment in where, printed
        assert "mapKeys(" not in where, printed
        assert "events.properties.`$active_feature_flags`" not in where, printed

    @parameterized.expand(
        [
            ("event_direct", "properties.$unparseable_properties", PropertyDefinition.Type.EVENT, False),
            (
                "event_extract",
                "JSONExtractString(properties, '$unparseable_properties')",
                PropertyDefinition.Type.EVENT,
                False,
            ),
            ("event_blob", "properties", PropertyDefinition.Type.EVENT, True),
            ("event_serialized", "toJSONString(properties)", PropertyDefinition.Type.EVENT, True),
            ("person_direct", "poe.properties.$unparseable_properties", PropertyDefinition.Type.PERSON, False),
            (
                "person_extract",
                "JSONExtractString(poe.properties, '$unparseable_properties')",
                PropertyDefinition.Type.PERSON,
                False,
            ),
            ("person_blob", "poe.properties", PropertyDefinition.Type.PERSON, True),
        ]
    )
    def test_quarantine_cannot_bypass_property_restrictions(
        self, _name: str, expression: str, property_type: int, blob: bool
    ) -> None:
        context = self._context()
        context.restricted_properties = {RestrictedProperty(name="secret", property_type=property_type)}
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(parse_select(f"SELECT {expression} FROM events"), context, "clickhouse")

        if blob:
            assert any(
                isinstance(value, list) and "$unparseable_properties" in value for value in context.values.values()
            ), printed
        else:
            assert "events.properties" not in printed, printed
            assert "events.person_properties" not in printed, printed

        unrestricted = self._print_select(f"SELECT {expression} FROM events")
        assert "JSONDropKeys" not in unrestricted, unrestricted
        assert "events.properties" in unrestricted or "events.person_properties" in unrestricted, unrestricted

    @parameterized.expand(
        [
            ("bare_document", "SELECT count() FROM events WHERE properties ILIKE '%pricing%'"),
            ("document_text", "SELECT count() FROM events WHERE toString(properties) ILIKE '%pricing%'"),
            ("person_document", "SELECT count() FROM events WHERE toString(poe.properties) ILIKE '%pricing%'"),
            (
                "having",
                "SELECT event FROM events GROUP BY event HAVING any(toString(properties)) ILIKE '%pricing%'",
            ),
            (
                "conditional_aggregate",
                "SELECT countIf(match(toString(properties), 'pricing')) FROM events",
            ),
            ("selected_document_text", "SELECT toString(properties) FROM events"),
            ("aggregated_document", "SELECT argMax(properties, timestamp) FROM events"),
            ("aggregated_document_in_tuple", "SELECT groupArray((uuid, properties)) FROM events"),
            ("document_keys", "SELECT count() FROM events WHERE has(JSONExtractKeys(properties), 'plan')"),
            ("keys_and_values", "SELECT JSONExtractKeysAndValues(properties, 'String') FROM events"),
            ("array_join_of_document_keys", "SELECT key FROM events ARRAY JOIN JSONExtractKeys(properties) AS key"),
            ("computed_key", "SELECT JSONExtractString(properties, event) FROM events"),
            ("json_path_function", "SELECT JSON_VALUE(properties, '$.plan') FROM events"),
            ("alias_reference", "SELECT properties AS p FROM events WHERE p ILIKE '%pricing%'"),
            ("key_read_on_aliased_document", "SELECT count() FROM events WHERE JSONHas(properties AS p, 'plan')"),
            (
                "document_in_filter_tuple",
                "SELECT uuid FROM events WHERE (uuid, properties) IN (SELECT uuid, properties FROM events)",
            ),
            ("sort_key", "SELECT uuid FROM events ORDER BY properties"),
            ("sort_by_column_number", "SELECT properties FROM events ORDER BY 1"),
            ("limit_by_column_number", "SELECT properties FROM events LIMIT 1 BY 1"),
            ("sort_by_tuple_alias", "SELECT (properties, uuid) AS pair FROM events ORDER BY pair"),
            ("distinct", "SELECT DISTINCT properties FROM events"),
            ("union_distinct", "SELECT properties FROM events UNION DISTINCT SELECT properties FROM events"),
            (
                "calculation_around_subquery",
                "SELECT JSONExtractKeys(properties) FROM (SELECT properties FROM events LIMIT 10)",
            ),
            (
                "filter_around_cte",
                "WITH recent AS (SELECT uuid, properties FROM events) "
                "SELECT uuid FROM recent WHERE toString(properties) ILIKE '%pricing%'",
            ),
            (
                "calculation_around_union",
                "SELECT toString(document) FROM (SELECT event AS document FROM events "
                "UNION ALL SELECT properties FROM events)",
            ),
            (
                "calculation_on_tuple_from_subquery",
                "SELECT toString(pair) FROM (SELECT (uuid, properties) AS pair FROM events)",
            ),
        ]
    )
    @tags_context(access_method=AccessMethod.PERSONAL_API_KEY)
    def test_native_events_table_rejects_whole_document_calculations(self, _name: str, select: str) -> None:
        with pytest.raises(QueryError, match="Can't filter, sort or calculate on the whole properties column"):
            self._print_select(select, use_new_events_schema=True)

        legacy = self._print_select(select, use_new_events_schema=False)
        assert "properties" in legacy, legacy

    @tags_context(access_method=AccessMethod.PERSONAL_API_KEY)
    def test_native_events_table_rejects_a_whole_document_calculation_on_events_read_with_flag_calls(self) -> None:
        context = self._context(use_new_events_schema=True)
        database = context.database
        assert database is not None
        database._flag_calls_union_enabled = True
        union_table = EventsWithFlagCallsTable()
        union_table.fields = database.get_table("events").fields
        database.tables.children["posthog"].children[EVENTS_WITH_FLAG_CALLS_TABLE] = TableNode(
            name=EVENTS_WITH_FLAG_CALLS_TABLE, table=union_table, hidden=True
        )
        select = parse_select(
            "SELECT count() FROM events WHERE event IN ('signup', '$feature_flag_called') "
            "AND toString(properties) ILIKE '%pricing%'"
        )

        with (
            patch("posthog.hogql.printer.utils.build_property_swapper"),
            pytest.raises(QueryError, match="Can't filter, sort or calculate on the whole properties column"),
        ):
            prepare_and_print_ast(select, context, "clickhouse")

    @parameterized.expand(
        [
            ("job_with_no_origin", {}, None, True),
            ("batch_export_run", {"product": Product.BATCH_EXPORT, "query_type": "batch_export"}, None, True),
            ("person_in_the_app", {"route_id": QUERY_API_ROUTE}, None, True),
            ("shared_link", {"route_id": QUERY_API_ROUTE, "access_method": AccessMethod.SHARING_TOKEN}, None, True),
            ("personal_api_key", {"access_method": AccessMethod.PERSONAL_API_KEY}, None, False),
            ("endpoint_call", {"access_method": AccessMethod.PROJECT_SECRET_API_KEY}, None, False),
            ("oauth_token", {"access_method": AccessMethod.OAUTH}, None, False),
            ("identity_assertion_token", {"access_method": AccessMethod.ID_JAG}, None, False),
            ("posthog_ai_in_the_app", {"route_id": QUERY_API_ROUTE, "product": Product.MAX_AI}, None, False),
            ("personal_api_key_of_a_listed_project", {"access_method": AccessMethod.PERSONAL_API_KEY}, 1, True),
            ("personal_api_key_of_an_unlisted_project", {"access_method": AccessMethod.PERSONAL_API_KEY}, 11, False),
            ("posthog_ai_in_a_listed_project", {"product": Product.MAX_AI}, 1, True),
        ]
    )
    def test_native_events_table_rejects_whole_document_calculations_by_sender_and_listed_project(
        self, _name: str, tags: dict[str, Any], listed_project: int | None, allowed: bool
    ) -> None:
        select = "SELECT toString(properties) FROM events"

        def project_is_in_the_flag(flag: str, *args: Any, **kwargs: Any) -> bool:
            listed = {"project": {"id": str(listed_project), "region": "EU"}}
            return flag == EVENTS_TABLE_WHOLE_PROPERTIES_FLAG and kwargs["group_properties"] == listed

        with (
            tags_context(**tags),
            override_settings(CLOUD_DEPLOYMENT="EU"),
            patch("posthog.models.event.new_events_schema.is_cloud", return_value=True),
            patch(
                "posthog.models.event.new_events_schema.posthoganalytics.feature_enabled",
                side_effect=project_is_in_the_flag,
            ),
        ):
            if allowed:
                assert "events.properties" in self._print_select(select, use_new_events_schema=True)
            else:
                with pytest.raises(QueryError, match="Can't filter, sort or calculate on the whole properties column"):
                    self._print_select(select, use_new_events_schema=True)

    @parameterized.expand(
        [
            ("select_list", "SELECT properties FROM events WHERE event = 'signup'"),
            ("document_in_tuple", "SELECT tuple(uuid, properties) FROM events"),
            ("document_through_subquery", "SELECT properties FROM (SELECT event, properties FROM events) LIMIT 10"),
            ("document_through_union_all", "SELECT properties FROM events UNION ALL SELECT properties FROM events"),
            ("key_read", "SELECT count() FROM events WHERE properties.plan = 'free'"),
            ("json_function", "SELECT count() FROM events WHERE JSONExtractString(properties, 'plan') = 'free'"),
            (
                "key_function_of_document_text_after_grouping",
                "SELECT JSONExtractString(toString(properties), '$feature/beta') AS beta, count() FROM events GROUP BY beta",
            ),
            ("aggregated_key_read", "SELECT countIf(properties.plan = 'free') FROM events"),
            (
                "computed_key_below_a_named_key",
                "SELECT JSONExtractString(properties, 'address', concat('ci', 'ty')) FROM events",
            ),
            (
                "key_read_in_a_filter_subquery",
                "SELECT count() FROM events WHERE uuid IN (SELECT uuid FROM events WHERE properties.plan = 'free')",
            ),
            ("document_limited_by_another_column", "SELECT event, properties FROM events LIMIT 1 BY event"),
            (
                "document_beside_a_named_window",
                "SELECT properties, row_number() OVER w AS n FROM events "
                "WINDOW w AS (PARTITION BY distinct_id ORDER BY timestamp)",
            ),
        ]
    )
    @tags_context(access_method=AccessMethod.PERSONAL_API_KEY)
    def test_native_events_table_keeps_key_reads_and_selected_documents(self, _name: str, select: str) -> None:
        printed = self._print_select(select, use_new_events_schema=True)

        assert "events.properties" in printed, printed


@override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
@pytest.mark.usefixtures("clickhouse_database")
class TestNewEventsSchemaArraySubcolumnsClickhouse(_NewEventsSchemaArraySubcolumnsHelpers, SimpleTestCase):
    @parameterized.expand(
        [
            ("ordinary", ["value"]),
            ("empty", [""]),
            ("empty_first", ["", "child"]),
            ("empty_middle", ["parent", "", "child"]),
            ("empty_last", ["parent", ""]),
            ("nested_percent", ["parent", "value%"]),
            ("empty_then_backtick", ["", "tick`key"]),
            ("percent_then_backtick", ["percent%", "tick`key"]),
            ("empty_then_backslash_backtick", ["", "slash\\`key"]),
            ("empty_then_control", ["", "line\nbreak\tkey"]),
            ("former_declared_list", ["$exception_types"]),
            ("grouped", ["value"], " GROUP BY ALL"),
            ("grouped_nested", ["parent", "child"], " GROUP BY ALL"),
        ]
    )
    def test_json_function_conversions_and_defaults_match_the_blob(
        self, _name: str, keys: list[str], grouping: str = ""
    ) -> None:
        values = [
            "null",
            '""',
            '"hello"',
            '"2.5"',
            '"1e3"',
            "true",
            "false",
            "1.5",
            "2.0",
            "1e21",
            "-1.5e-7",
            "-2",
            "0",
            '[1,"two"]',
            '{"name":"example"}',
        ]
        # Wrap the raw value text, because re-serializing it would rewrite number tokens such as `1e21`.
        prefix = "".join(f"{{{json.dumps(key)}:" for key in keys)
        suffix = "}" * len(keys)
        documents = ["{}", *(prefix + value + suffix for value in values)]
        path = ", ".join(escape_hogql_string(key) for key in keys)
        expressions = [
            f"JSONExtractString(properties, {path})",
            f"JSONExtractInt(properties, {path})",
            f"JSONExtractUInt(properties, {path})",
            f"JSONExtractFloat(properties, {path})",
            f"JSONExtractBool(properties, {path})",
            f"JSONExtract(properties, {path}, 'Nullable(Int64)')",
            f"JSONExtract(properties, {path}, 'Nullable(Bool)')",
            f"JSONExtract(properties, {path}, 'String')",
            f"JSONExtract(properties, {path}, 'Nullable(String)')",
            f"JSONExtract(properties, {path}, 'Float64')",
            f"JSONExtract(properties, {path}, 'Nullable(Float64)')",
            f"JSONLength(properties, {path})",
            f"JSONType(properties, {path})",
            f"JSONExtractRaw(toString(properties), {path}) IN ('true', '1')",
        ]
        query = "SELECT distinct_id, " + ", ".join(expressions) + f" FROM events{grouping} ORDER BY distinct_id"
        results = []
        for native in (False, True):
            context = self._context(use_new_events_schema=native)
            context.modifiers.propertyGroupsMode = PropertyGroupsMode.DISABLED
            context.modifiers.materializationMode = MaterializationMode.DISABLED
            with patch("posthog.hogql.printer.utils.build_property_swapper"):
                sql, _ = prepare_and_print_ast(parse_select(query), context, "clickhouse")
            table = "events_json" if native else "events"
            properties = "CAST(document, 'JSON')" if native else "document"
            prefix = (
                f"WITH {table} AS (SELECT 1 AS team_id, toString(item.1) AS distinct_id, item.2 AS document, "
                f"{properties} AS properties FROM (SELECT "
                "arrayJoin(arrayZip(range(length(%(documents)s)), %(documents)s)) AS item)) "
            )
            stored = [native_stored_document(document) for document in documents] if native else documents
            rows = sync_execute(prefix + sql, {**context.values, "documents": stored})
            results.append(rows)
        assert results[0] == results[1]

    @parameterized.expand(
        [
            (
                "comparison",
                "SELECT toString(properties.value) AS value, "
                "if(toString(properties.value) = 'ready', 1, 0), count() "
                "FROM events GROUP BY value ORDER BY value",
                ['{"value":"done"}', '{"value":"ready"}', '{"value":"ready"}'],
                [("done", 0, 1), ("ready", 1, 2)],
            ),
            (
                "numeric",
                "SELECT toFloat(properties.value) AS value, count() "
                "FROM events GROUP BY properties.value ORDER BY value",
                ['{"value":"2"}', '{"value":"7"}', '{"value":"7"}'],
                [(2.0, 1), (7.0, 2)],
            ),
        ]
        + [
            (name, query, ['{"value":"2"}', '{"value":"07"}', '{"value":"7"}', '{"value":"7"}'], expected)
            for name, query, expected in [
                (
                    "alias",
                    "SELECT properties.value AS original, toFloat(original), count() "
                    "FROM events GROUP BY original ORDER BY original",
                    [("07", 7.0, 1), ("2", 2.0, 1), ("7", 7.0, 2)],
                ),
                (
                    "having_order",
                    "SELECT properties.value AS original, count() FROM events GROUP BY properties.value "
                    "HAVING toFloat(properties.value) > 2 ORDER BY toInt(properties.value), original",
                    [("07", 1), ("7", 2)],
                ),
                (
                    "window",
                    "SELECT properties.value AS original, sum(toFloat(properties.value)) OVER () "
                    "FROM events GROUP BY properties.value ORDER BY original",
                    [("07", 16.0), ("2", 16.0), ("7", 16.0)],
                ),
                (
                    "nested_aggregate",
                    "SELECT properties.value AS original, sum(sum(toFloat(properties.value))) OVER () "
                    "FROM events GROUP BY properties.value ORDER BY original",
                    [("07", 23.0), ("2", 23.0), ("7", 23.0)],
                ),
                (
                    "named_window_limit_by",
                    "SELECT properties.value AS original, sum(toFloat(properties.value)) OVER w AS total "
                    "FROM events GROUP BY properties.value "
                    "WINDOW w AS (PARTITION BY toInt(properties.value) ORDER BY toInt(properties.value) "
                    "ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) "
                    "ORDER BY original LIMIT 1 BY toInt(properties.value)",
                    [("07", 14.0), ("2", 2.0)],
                ),
                (
                    "explicit_conversion",
                    "SELECT toFloat(properties.value) AS numeric, count() "
                    "FROM events GROUP BY toFloat(properties.value) ORDER BY numeric",
                    [(2.0, 1), (7.0, 3)],
                ),
                (
                    "group_by_all",
                    "SELECT toFloat(properties.value) AS numeric, count() FROM events GROUP BY ALL ORDER BY numeric",
                    [(2.0, 1), (7.0, 3)],
                ),
                (
                    "subquery_cte",
                    "WITH grouped AS (SELECT properties.value AS original, sum(toFloat(properties.value)) AS total "
                    "FROM events GROUP BY properties.value) "
                    "SELECT toFloat(original), sum(total) FROM grouped GROUP BY original ORDER BY original",
                    [(7.0, 7.0), (2.0, 2.0), (7.0, 14.0)],
                ),
                (
                    "group_by_all_mixed_aggregate",
                    "SELECT toFloat(properties.value) + sum(toFloat(properties.value)) AS total, count() "
                    "FROM events GROUP BY ALL ORDER BY total",
                    [(4.0, 1), (28.0, 3)],
                ),
                (
                    "nested_select",
                    "SELECT properties.value AS original, (SELECT sum(toFloat(properties.value)) FROM events), "
                    "toFloat(properties.value) FROM events GROUP BY properties.value ORDER BY original",
                    [("07", 23.0, 7.0), ("2", 23.0, 2.0), ("7", 23.0, 7.0)],
                ),
                (
                    "ungrouped_property",
                    "SELECT properties.value FROM events GROUP BY toFloat(properties.value)",
                    None,
                ),
                (
                    "ungrouped_window",
                    "SELECT count(), sum(toFloat(properties.value)) OVER () FROM events GROUP BY ALL",
                    None,
                ),
            ]
        ]
        + [
            (
                mode,
                f"SELECT properties.value AS original, toFloat(properties.value), count() FROM events "
                f"GROUP BY {grouping} ORDER BY original",
                ['{"value":"2"}', '{"value":"7"}', '{"value":"7"}'],
                [("2", 2.0, 1), ("7", 7.0, 2), (None, None, 3)],
            )
            for mode, grouping in [
                ("rollup", "ROLLUP(properties.value)"),
                ("cube", "CUBE(properties.value)"),
                ("grouping_sets", "GROUPING SETS ((properties.value), ())"),
            ]
        ]
        + [
            (
                "numeric_metadata",
                "SELECT properties.value AS numeric, count() FROM events GROUP BY properties.value ORDER BY numeric",
                ['{"value":"2"}', '{"value":"07"}', '{"value":"7"}', '{"value":"7"}'],
                [(2.0, 1), (7.0, 3)],
                "Numeric",
            ),
            (
                "null_and_invalid",
                "SELECT properties.value AS original, toFloat(properties.value), count() "
                "FROM events GROUP BY properties.value ORDER BY original",
                ["{}", '{"value":null}', '{"value":""}', '{"value":"invalid"}', '{"value":"7"}'],
                [("", None, 1), ("7", 7.0, 1), ("invalid", None, 1), (None, None, 2)],
                "String",
                ("blob", "native"),
            ),
        ]
    )
    def test_grouped_property_queries(
        self,
        _name: str,
        query: str,
        documents: list[str],
        expected: list[tuple[object, ...]] | None,
        property_type: str = "String",
        readers: tuple[str, ...] = ("blob", "map", "native"),
    ) -> None:
        for reader in readers:
            with self.subTest(reader=reader):
                context = self._context(
                    use_new_events_schema=reader == "native", event_properties={"value": {"type": property_type}}
                )
                context.modifiers.propertyGroupsMode = (
                    PropertyGroupsMode.OPTIMIZED if reader == "map" else PropertyGroupsMode.DISABLED
                )
                context.modifiers.materializationMode = (
                    MaterializationMode.LEGACY_NULL_AS_NULL if reader == "map" else MaterializationMode.DISABLED
                )
                with patch("posthog.hogql.printer.utils.build_property_swapper"):
                    printed, _ = prepare_and_print_ast(parse_select(query), context, "clickhouse")
                if reader == "map":
                    assert "properties_group_custom" in printed
                source = (
                    "events_json AS (SELECT 1 AS team_id, CAST(document, 'JSON') AS properties "
                    "FROM (SELECT arrayJoin(%(documents)s) AS document)) "
                    if reader == "native"
                    else "events AS (SELECT 1 AS team_id, document AS properties, "
                    "CAST(JSONExtractKeysAndValues(document, 'String'), 'Map(String, String)') AS properties_group_custom "
                    "FROM (SELECT arrayJoin(%(documents)s) AS document)) "
                )
                sql = "WITH " + source + printed
                if printed.startswith("WITH "):
                    sql = "WITH " + source.rstrip() + ", " + printed.removeprefix("WITH ")
                stored = (
                    [native_stored_document(document) for document in documents] if reader == "native" else documents
                )
                if expected is None:
                    with pytest.raises(ServerException) as failure:
                        sync_execute(sql, {**context.values, "documents": stored})
                    assert failure.value.code == 215
                else:
                    rows = sync_execute(sql, {**context.values, "documents": stored})
                    assert rows == expected

    @parameterized.expand([("declared", EVENTS_PROPERTIES_JSON_TYPE()), ("dynamic", "JSON")])
    def test_string_paths_read_empty_as_null(self, _name: str, json_type: str) -> None:
        context = self._context()
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(
                parse_select(
                    "SELECT properties.$browser, properties.$browser IS NULL, "
                    "properties.$browser IS NOT NULL FROM events"
                ),
                context,
                "clickhouse",
            )
        rows = sync_execute(
            "WITH events_json AS (SELECT 1 AS team_id, CAST(arrayJoin(%(documents)s), %(json_type)s) AS properties) "
            + printed,
            {
                **context.values,
                "json_type": json_type,
                "documents": [
                    "{}",
                    '{"$browser":""}',
                    '{"$browser":"null"}',
                    '{"$browser":"Chrome"}',
                    '{"$browser":"[]"}',
                    '{"$browser":"{}"}',
                ],
            },
        )
        assert rows == [(None, 1, 0), (None, 1, 0), ("null", 0, 1), ("Chrome", 0, 1), ("[]", 0, 1), ("{}", 0, 1)]

    @parameterized.expand(
        [
            (
                name,
                json_type,
                "toFloat(properties.$screen_height), toFloat(properties.custom)",
                2,
                True,
            )
            for name, json_type in (("declared", EVENTS_PROPERTIES_JSON_TYPE()), ("dynamic", "JSON"))
        ]
        + [
            (
                f"{name}_inside_a_value",
                json_type,
                "toFloat(properties.nested.score), toFloat(properties.numbers[1]), "
                "toFloat(properties.objects[1].score)",
                3,
                False,
            )
            for name, json_type in (("declared", EVENTS_PROPERTIES_JSON_TYPE()), ("dynamic", "JSON"))
        ]
    )
    def test_numeric_casts_preserve_mixed_native_types(
        self, _name: str, json_type: str, select: str, width: int, reads_subcolumn_directly: bool
    ) -> None:
        context = self._context()
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(parse_select(f"SELECT {select} FROM events"), context, "clickhouse")
        if reads_subcolumn_directly:
            for unwanted in ("dynamicElement", "JSONExtract", "replaceRegexpAll", "toJSONString"):
                assert unwanted not in printed, printed
        values = [42, 2**63, 2.5, "3.75", "invalid", None, ""]
        rows = sync_execute(
            "WITH events_json AS (SELECT 1 AS team_id, CAST(arrayJoin(%(documents)s), %(json_type)s) AS properties) "
            + printed,
            {
                **context.values,
                "json_type": json_type,
                "documents": [
                    native_stored_document(
                        json.dumps(
                            {
                                "$screen_height": value,
                                "custom": value,
                                "nested": {"score": value},
                                "numbers": [value],
                                "objects": [{"score": value}],
                            }
                        )
                    )
                    for value in values
                ],
            },
        )
        assert rows == [
            (42.0,) * width,
            (float(2**63),) * width,
            (2.5,) * width,
            (3.75,) * width,
            (None,) * width,
            (None,) * width,
            (None,) * width,
        ]

    @parameterized.expand(
        [
            ("text_equals", "properties.step = 'template'", [1, 0, 0, 0, 0, 0, 0, 0]),
            ("text_not_equals", "properties.step != 'template'", [0, 1, 1, 1, 1, 1, 1, 1]),
            ("text_in", "properties.step IN ('template', 'domain')", [1, 1, 0, 0, None, 0, 0, 0]),
            ("text_and_number_in", "properties.step IN ('template', '5')", [1, 0, 1, 1, None, 0, 0, 0]),
            ("number_equals", "properties.step = '5'", [0, 0, 1, 1, 0, 0, 0, 0]),
            ("non_finite_text", "properties.step = 'nan'", [0, 0, 0, 0, 0, 1, 0, 0]),
            ("empty_equals", "properties.step = ''", [0, 0, 0, 0, 0, 0, 1, 0]),
            ("empty_not_equals", "properties.step != ''", [1, 1, 1, 1, 1, 1, 0, 1]),
            ("empty_in", "properties.step IN ('', '5')", [0, 0, 1, 1, None, 0, 1, 0]),
            ("array_text_equals", "properties.step = '[5]'", [0, 0, 0, 0, 0, 0, 0, 1]),
        ]
    )
    def test_numeric_property_compared_to_text_matches_text(
        self, _name: str, predicate: str, expected: list[int | None]
    ) -> None:
        context = self._context(event_properties={"step": {"type": "Numeric"}})
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(parse_select(f"SELECT {predicate} FROM events"), context, "clickhouse")
        rows = sync_execute(
            "WITH events_json AS (SELECT 1 AS team_id, CAST(arrayJoin(%(documents)s), 'JSON') AS properties) "
            + printed,
            {
                **context.values,
                "documents": [
                    '{"step":"template"}',
                    '{"step":"domain"}',
                    '{"step":5}',
                    '{"step":"5"}',
                    "{}",
                    '{"step":"nan"}',
                    '{"step":""}',
                    native_stored_document('{"step":[5]}'),
                ],
            },
        )
        assert [row[0] for row in rows] == expected

    @parameterized.expand(
        [
            ("text_equals", "properties.opted_in = 'pending'", [1, 0, 0, 0, 0, 0, 0]),
            ("text_not_equals", "properties.opted_in != 'pending'", [0, 1, 1, 1, 1, 1, 1]),
            ("text_in", "properties.opted_in IN ('pending', 'declined')", [1, 1, 0, 0, None, 0, 0]),
            ("text_and_boolean_in", "properties.opted_in IN ('pending', 'true')", [1, 0, 1, 1, None, 0, 0]),
            ("boolean_text_equals", "properties.opted_in = 'true'", [0, 0, 1, 1, 0, 0, 0]),
            ("boolean_digit_equals", "properties.opted_in = '1'", [0, 0, 1, 1, 0, 0, 0]),
            ("boolean_yes_equals", "properties.opted_in = 'YeS'", [0, 0, 1, 1, 0, 0, 0]),
            ("boolean_no_equals", "properties.opted_in = 'No'", [0, 0, 0, 0, 0, 1, 0]),
            ("boolean_t_equals", "properties.opted_in = 'T'", [0, 0, 1, 1, 0, 0, 0]),
            ("boolean_f_equals", "properties.opted_in = 'F'", [0, 0, 0, 0, 0, 1, 0]),
            ("empty_equals", "properties.opted_in = ''", [0, 0, 0, 0, 0, 0, 1]),
            (
                "boolean_true_aliases_in",
                "countIf(properties.opted_in IN ('true', '1', 'T', 'Y', 'YeS', 'ON', 'Enable', 'Enabled'))",
                [2],
            ),
            (
                "boolean_false_aliases_in",
                "countIf(properties.opted_in IN ('false', '0', 'F', 'N', 'No', 'OFF', 'Disable', 'Disabled'))",
                [1],
            ),
        ]
    )
    def test_boolean_property_compared_to_text_matches_text(
        self, _name: str, predicate: str, expected: list[int | None]
    ) -> None:
        context = self._context(event_properties={"opted_in": {"type": "Boolean"}})
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(parse_select(f"SELECT {predicate} FROM events"), context, "clickhouse")
        rows = sync_execute(
            "WITH events_json AS (SELECT 1 AS team_id, CAST(arrayJoin(%(documents)s), 'JSON') AS properties) "
            + printed,
            {
                **context.values,
                "documents": [
                    '{"opted_in":"pending"}',
                    '{"opted_in":"declined"}',
                    '{"opted_in":true}',
                    '{"opted_in":"true"}',
                    "{}",
                    '{"opted_in":false}',
                    '{"opted_in":""}',
                ],
            },
        )
        assert [row[0] for row in rows] == expected

    @parameterized.expand(
        [
            ("empty_equals", "properties.signed_up_at = ''", [0, 1, 0, 0]),
            ("empty_in", "properties.signed_up_at IN ('', '2024-05-06')", [0, None, None, 1]),
        ]
    )
    def test_datetime_property_compared_to_empty_text_matches_text(
        self, _name: str, predicate: str, expected: list[int]
    ) -> None:
        context = self._context(event_properties={"signed_up_at": {"type": "DateTime"}})
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(parse_select(f"SELECT {predicate} FROM events"), context, "clickhouse")
        rows = sync_execute(
            "WITH events_json AS (SELECT 1 AS team_id, CAST(arrayJoin(%(documents)s), 'JSON') AS properties) "
            + printed,
            {
                **context.values,
                "documents": [
                    '{"signed_up_at":"2024-04-06 07:08:09"}',
                    '{"signed_up_at":""}',
                    "{}",
                    '{"signed_up_at":"2024-05-06 00:00:00"}',
                ],
            },
        )
        assert [row[0] for row in rows] == expected

    @parameterized.expand(
        [
            (name, property_name, value)
            for name, property_name, value in [
                ("typed_array", "$exception_types", ["a", '"b"', "https://example.com/path", r"a\/b", r"a\\/b"]),
                ("dynamic_array", "custom_array", ["a", '"b"', "https://example.com/path", r"a\/b", r"a\\/b"]),
                (
                    "object",
                    "custom_object",
                    {
                        "empty": "",
                        "escaped": '\u0001"\\\t',
                        "url": "https://example.com/path",
                        "number": 2**63,
                        "path": r"a\/b",
                        "double_backslash": r"a\\/b",
                    },
                ),
            ]
        ]
    )
    def test_raw_property_helper_reads_only_one_json_subcolumn(
        self, _name: str, property_name: str, value: list[str] | dict[str, str | int]
    ) -> None:
        expression, _ = get_property_string_expr(
            "events",
            property_name,
            "%(property_key)s",
            "events.properties",
            use_new_events_schema=True,
        )
        escaped_property_name = f"`{property_name}`" if property_name.startswith("$") else property_name

        assert f"events.properties.{escaped_property_name}" in expression
        assert "toJSONString(events.properties)" not in expression

        rows = sync_execute(
            f"SELECT {expression} FROM (SELECT CAST(arrayJoin(%(documents)s), %(json_type)s) AS properties) AS events",
            {
                "property_key": property_name,
                "json_type": EVENTS_PROPERTIES_JSON_TYPE(),
                "documents": [native_stored_document(json.dumps({property_name: item})) for item in [value, [], None]],
            },
        )
        assert json.loads(rows[0][0]) == value
        assert "https://example.com/path" in rows[0][0]
        assert rows[1:] == [("[]",), ("",)]

    @parameterized.expand(
        [
            ("event", "properties", PropertyDefinition.Type.EVENT),
            ("person", "poe.properties", PropertyDefinition.Type.PERSON),
        ]
    )
    def test_nested_restrictions_mask_parent_and_computed_key_reads(
        self, _name: str, field: str, property_type: int
    ) -> None:
        context = self._context()
        context.restricted_properties = {RestrictedProperty(name="$groups.organization", property_type=property_type)}
        query = parse_select(
            f"""SELECT {field}.$groups,
                {field}.$groups.organization,
                {field}.$groups.project,
                JSONHas({field}, '$groups', 'organization'),
                JSONHas({field}, '$groups', if(event = 'synthetic', 'organization', 'project')),
                JSONHas({field}, '$groups', 'project'),
                toJSONString(tuple({field}))
            FROM events"""
        )
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(query, context, "clickhouse")
        [row] = sync_execute(
            """WITH events_json AS (
                SELECT 1 AS team_id, 'synthetic' AS event,
                    CAST(%(document)s, %(event_type)s) AS properties,
                    CAST(%(document)s, %(person_type)s) AS person_properties,
                    CAST('{}', %(temporary_type)s) AS temporary_properties,
                    CAST([], 'Array(String)') AS properties_null_keys,
                    CAST([], 'Array(String)') AS temporary_properties_null_keys,
                    CAST([], 'Array(String)') AS person_properties_null_keys
            ) """
            + printed,
            {
                **context.values,
                "document": native_stored_document('{"$groups":{"organization":"hidden","project":"visible"}}'),
                "event_type": EVENTS_PROPERTIES_JSON_TYPE(),
                "person_type": PERSON_PROPERTIES_JSON_TYPE(),
                "temporary_type": TEMPORARY_PROPERTIES_JSON_TYPE,
            },
        )
        assert row == (
            '{"project":"visible"}',
            None,
            "visible",
            0,
            0,
            1,
            '["{\\"$groups\\":{\\"project\\":\\"visible\\"}}"]',
        )

    def test_person_restriction_masks_set_containers_on_events(self) -> None:
        context = self._context()
        context.restricted_properties = {
            RestrictedProperty(name=name, property_type=PropertyDefinition.Type.PERSON)
            for name in ("email", "user.email")
        }
        query = parse_select(
            """SELECT properties.$set,
                properties.$set.email,
                properties.$set."user.email" AS dotted_set,
                properties.$set.name,
                properties.$set_once.email,
                properties.$set_once."user.email" AS dotted_set_once,
                properties.email,
                JSONHas(properties, '$set', 'email'),
                JSONHas(properties, '$set', 'user.email'),
                JSONExtractString(properties, '$set_once', 'email'),
                toJSONString(tuple(properties.$set))
            FROM events"""
        )
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(query, context, "clickhouse")
        [row] = sync_execute(
            """WITH events_json AS (
                SELECT 1 AS team_id, '$identify' AS event,
                    CAST(%(document)s, %(event_type)s) AS properties,
                    CAST('{}', %(person_type)s) AS person_properties,
                    CAST(%(temporary_document)s, %(temporary_type)s) AS temporary_properties,
                    CAST([], 'Array(String)') AS properties_null_keys,
                    CAST([], 'Array(String)') AS temporary_properties_null_keys,
                    CAST([], 'Array(String)') AS person_properties_null_keys
            ) """
            + printed,
            {
                **context.values,
                "document": '{"email":"event-level"}',
                # The native cleaner stores $set and $set_once in temporary_properties, so a read of either
                # container comes from that document.
                "temporary_document": native_stored_document(
                    '{"$set":{"email":"hidden","user.email":"hidden","name":"visible"},'
                    '"$set_once":{"email":"hidden","user.email":"hidden"}}'
                ),
                "event_type": EVENTS_PROPERTIES_JSON_TYPE(),
                "person_type": PERSON_PROPERTIES_JSON_TYPE(),
                "temporary_type": TEMPORARY_PROPERTIES_JSON_TYPE,
            },
        )
        # `email` as an event property is a different property and stays readable.
        assert row == (
            '{"name":"visible"}',
            None,
            None,
            "visible",
            None,
            None,
            "event-level",
            0,
            0,
            "",
            '["{\\"name\\":\\"visible\\"}"]',
        )

    def test_person_restriction_masks_set_containers_on_legacy_events(self) -> None:
        context = self._context(use_new_events_schema=False)
        context.restricted_properties = {RestrictedProperty(name="email", property_type=PropertyDefinition.Type.PERSON)}
        query = parse_select("SELECT properties.$set.email, properties.$set, properties.email FROM events")
        with patch("posthog.hogql.printer.utils.build_property_swapper"):
            printed, _ = prepare_and_print_ast(query, context, "clickhouse")
        select_list = printed.split("FROM")[0]
        # The nested read is a constant, never an extract that could reach the raw blob.
        assert select_list.startswith("SELECT NULL AS `$set__email`,"), printed
        # The container read comes from the scrubbed blob, which drops the nested path.
        assert JSON_DROP_KEYS_CLICKHOUSE_NAME in select_list, printed
        dropped = [value for value in context.values.values() if isinstance(value, list)]
        assert any("$set.email" in value and "$set_once.email" in value for value in dropped), context.values
        # The event-level `email` is unrestricted and still read from the blob.
        assert "email" not in {key for value in dropped for key in value}, context.values


class TestPropertyTypes(BaseTest):
    snapshot: Any
    maxDiff = None

    def setUp(self):
        super().setUp()
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:1",
            properties={"name": "org1", "inty": 1},
        )
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.EVENT,
            name="$screen_height",
            defaults={"property_type": "Numeric"},
        )
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.EVENT,
            name="$screen_width",
            defaults={"property_type": "Numeric"},
        )
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.EVENT,
            name="bool",
            defaults={"property_type": "Boolean"},
        )
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.PERSON,
            name="tickets",
            defaults={"property_type": "Numeric"},
        )
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.PERSON,
            name="provided_timestamp",
            defaults={"property_type": "DateTime"},
        )
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.PERSON,
            name="$initial_browser",
            defaults={"property_type": "String"},
        )
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.GROUP,
            name="inty",
            defaults={"property_type": "Numeric", "group_type_index": 0},
        )
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.GROUP,
            name="group_boolean",
            defaults={"property_type": "Boolean", "group_type_index": 0},
        )

    def _events_schema_snapshot(self):
        self.snapshot.session.pytest_session.config.option.warn_unused_snapshots = True
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            return self.snapshot(name="new_events_schema", extension_class=NewEventsSchemaSnapshotExtension)
        return self.snapshot

    def _plan_where_comparison(
        self,
        select: str,
        restricted_properties: set[RestrictedProperty] | None = None,
    ) -> PropertyComparisonPlan:
        context, resolved = self._resolve_select(select, restricted_properties=restricted_properties)
        comparison = cast(ast.CompareOperation, resolved.where)
        plan = plan_property_comparison(comparison, context)
        assert plan is not None
        return plan

    def _resolve_select(
        self,
        select: str,
        restricted_properties: set[RestrictedProperty] | None = None,
    ) -> tuple[HogQLContext, ast.SelectQuery]:
        """Resolve types and build the property-swapper registry without preparing further.

        The planner is an analysis over the resolved AST; the prepared AST has already been lowered past the point
        where property reads are recognizable (they become bare physical-column expressions), so the planner must be
        fed its actual pipeline-position input.
        """
        expr = parse_select(select)
        context = HogQLContext(team_id=self.team.pk, team=self.team, enable_select_queries=True)
        if restricted_properties is not None:
            context.restricted_properties = restricted_properties
        context.database = Database.create_for(context.team_id, modifiers=context.modifiers, team=context.team)
        node = cast(ast.SelectQuery, resolve_types(expr, context, dialect="clickhouse"))
        build_property_swapper(node, context)
        return context, node

    def _prepare_select(
        self,
        select: str,
        restricted_properties: set[RestrictedProperty] | None = None,
    ) -> tuple[HogQLContext, ast.SelectQuery]:
        expr = parse_select(select)
        context = HogQLContext(team_id=self.team.pk, team=self.team, enable_select_queries=True)
        if restricted_properties is not None:
            context.restricted_properties = restricted_properties

        _, prepared = prepare_and_print_ast(expr, context, "clickhouse")
        assert isinstance(prepared, ast.SelectQuery)
        return context, prepared

    def test_property_comparison_planner_marks_string_minmax_ready(self) -> None:
        property_name = "$session_id" if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else "$browser"
        with materialized("events", property_name, is_nullable=True, create_minmax_index=True):
            plan = self._plan_where_comparison(f"select count() from events where properties.{property_name} < 'm'")

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert plan.access.source.kind == PropertySourceKind.JSON
            assert plan.access.semantic_type == ast.StringType(nullable=True)
            assert plan.access.source.physical_type == ast.StringType(nullable=True)
            assert plan.physical_compatibility == ComparisonCompatibility.DEFINITELY_COMPATIBLE
            assert plan.can_compare_physical_source_directly is True
            assert plan.can_use_minmax_index is False
            assert plan.minmax_blocker == PropertyMinmaxBlocker.NO_MINMAX_INDEX
            return

        assert plan.access.source.kind == PropertySourceKind.MATERIALIZED_COLUMN
        assert plan.access.semantic_type == ast.StringType(nullable=True)
        assert plan.access.source.physical_type == ast.StringType(nullable=True)
        assert plan.physical_compatibility == ComparisonCompatibility.DEFINITELY_COMPATIBLE
        assert plan.can_compare_physical_source_directly is True
        assert plan.can_use_minmax_index is True
        assert plan.minmax_blocker is None

    def test_property_comparison_planner_blocks_numeric_minmax_until_source_type_matches(self) -> None:
        with materialized("events", "$screen_width", is_nullable=True, create_minmax_index=True):
            plan = self._plan_where_comparison("select count() from events where properties.$screen_width < 5")

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert plan.access.source.kind == PropertySourceKind.JSON
            assert plan.access.semantic_type == ast.FloatType(nullable=True)
            assert plan.access.source.physical_type == ast.StringType(nullable=True)
            assert plan.semantic_compatibility == ComparisonCompatibility.CHEAP_CAST
            assert plan.physical_compatibility == ComparisonCompatibility.EXPENSIVE_CAST
            assert plan.can_compare_physical_source_directly is False
            assert plan.can_use_minmax_index is False
            assert plan.minmax_blocker == PropertyMinmaxBlocker.NO_MINMAX_INDEX
            return

        assert plan.access.source.kind == PropertySourceKind.MATERIALIZED_COLUMN
        assert plan.access.semantic_type == ast.FloatType(nullable=True)
        assert plan.access.source.physical_type == ast.StringType(nullable=True)
        assert plan.semantic_compatibility == ComparisonCompatibility.CHEAP_CAST
        assert plan.physical_compatibility == ComparisonCompatibility.EXPENSIVE_CAST
        assert plan.can_compare_physical_source_directly is False
        assert plan.can_use_minmax_index is False
        assert plan.minmax_blocker == PropertyMinmaxBlocker.SOURCE_TYPE_DIFFERS_FROM_PROPERTY_TYPE

    def test_property_comparison_planner_allows_numeric_minmax_when_source_type_matches(self) -> None:
        fake_column = FakeMaterializedColumn(
            name="mat_$screen_width",
            is_nullable=True,
            type="Nullable(Float64)",
            has_minmax_index=True,
        )

        with patch(
            "posthog.clickhouse.materialized_columns.get_enabled_materialized_columns_by_table",
            return_value={"events": {("$screen_width", "properties"): fake_column}},
        ):
            plan = self._plan_where_comparison("select count() from events where properties.$screen_width < 5")

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert plan.access.source.kind == PropertySourceKind.JSON
            assert plan.access.semantic_type == ast.FloatType(nullable=True)
            assert plan.access.source.physical_type == ast.StringType(nullable=True)
            assert plan.semantic_compatibility == ComparisonCompatibility.CHEAP_CAST
            assert plan.physical_compatibility == ComparisonCompatibility.EXPENSIVE_CAST
            assert plan.literal_conversion == PropertyLiteralConversion.NONE
            assert plan.can_compare_physical_source_directly is False
            assert plan.can_use_minmax_index is False
            assert plan.minmax_blocker == PropertyMinmaxBlocker.NO_MINMAX_INDEX
            return

        assert plan.access.source.kind == PropertySourceKind.MATERIALIZED_COLUMN
        assert plan.access.semantic_type == ast.FloatType(nullable=True)
        assert plan.access.source.physical_type == ast.FloatType(nullable=True)
        assert plan.semantic_compatibility == ComparisonCompatibility.CHEAP_CAST
        assert plan.physical_compatibility == ComparisonCompatibility.CHEAP_CAST
        assert plan.literal_conversion == PropertyLiteralConversion.NONE
        assert plan.can_compare_physical_source_directly is True
        assert plan.can_use_minmax_index is True
        assert plan.minmax_blocker is None

    def test_property_comparison_planner_blocks_datetime_minmax_until_source_type_matches(self) -> None:
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.EVENT,
            name="event_time_prop",
            defaults={"property_type": "DateTime"},
        )
        with materialized("events", "event_time_prop", is_nullable=True, create_minmax_index=True):
            plan = self._plan_where_comparison(
                "select count() from events where properties.event_time_prop < toDateTime('2024-01-01')"
            )

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert plan.access.source.kind == PropertySourceKind.JSON
            assert plan.access.semantic_type == ast.DateTimeType(nullable=True)
            assert plan.access.source.physical_type == ast.StringType(nullable=True)
            assert plan.semantic_compatibility == ComparisonCompatibility.DEFINITELY_COMPATIBLE
            assert plan.physical_compatibility == ComparisonCompatibility.EXPENSIVE_CAST
            assert plan.can_compare_physical_source_directly is False
            assert plan.can_use_minmax_index is False
            assert plan.minmax_blocker == PropertyMinmaxBlocker.NO_MINMAX_INDEX
            return

        assert plan.access.source.kind == PropertySourceKind.MATERIALIZED_COLUMN
        assert plan.access.semantic_type == ast.DateTimeType(nullable=True)
        assert plan.access.source.physical_type == ast.StringType(nullable=True)
        assert plan.semantic_compatibility == ComparisonCompatibility.DEFINITELY_COMPATIBLE
        assert plan.physical_compatibility == ComparisonCompatibility.EXPENSIVE_CAST
        assert plan.can_compare_physical_source_directly is False
        assert plan.can_use_minmax_index is False
        assert plan.minmax_blocker == PropertyMinmaxBlocker.SOURCE_TYPE_DIFFERS_FROM_PROPERTY_TYPE

    def test_property_comparison_planner_allows_datetime_minmax_when_literal_can_move_to_value_side(self) -> None:
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.EVENT,
            name="event_time_prop",
            defaults={"property_type": "DateTime"},
        )
        fake_column = FakeMaterializedColumn(
            name="mat_event_time_prop",
            is_nullable=True,
            type="Nullable(DateTime64(6, 'UTC'))",
            has_minmax_index=True,
        )

        with patch(
            "posthog.clickhouse.materialized_columns.get_enabled_materialized_columns_by_table",
            return_value={"events": {("event_time_prop", "properties"): fake_column}},
        ):
            plan = self._plan_where_comparison(
                "select count() from events where properties.event_time_prop < '2024-01-01'"
            )

        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert plan.access.source.kind == PropertySourceKind.JSON
            assert plan.access.semantic_type == ast.DateTimeType(nullable=True)
            assert plan.access.source.physical_type == ast.StringType(nullable=True)
            assert plan.semantic_compatibility == ComparisonCompatibility.EXPENSIVE_CAST
            assert plan.physical_compatibility == ComparisonCompatibility.DEFINITELY_COMPATIBLE
            assert plan.literal_conversion == PropertyLiteralConversion.NONE
            assert plan.can_compare_physical_source_directly is False
            assert plan.can_use_minmax_index is False
            assert plan.minmax_blocker == PropertyMinmaxBlocker.NO_MINMAX_INDEX
            return

        assert plan.access.source.kind == PropertySourceKind.MATERIALIZED_COLUMN
        assert plan.access.semantic_type == ast.DateTimeType(nullable=True)
        assert plan.access.source.physical_type == ast.DateTimeType(nullable=True)
        assert plan.semantic_compatibility == ComparisonCompatibility.EXPENSIVE_CAST
        assert plan.physical_compatibility == ComparisonCompatibility.EXPENSIVE_CAST
        assert plan.literal_conversion == PropertyLiteralConversion.DATETIME
        assert plan.can_compare_physical_source_directly is True
        assert plan.can_use_minmax_index is True
        assert plan.minmax_blocker is None

    def test_property_comparison_planner_respects_restricted_property_materialization(self) -> None:
        with materialized("events", "$browser", is_nullable=True, create_minmax_index=True):
            plan = self._plan_where_comparison(
                "select count() from events where properties.$browser < 'm'",
                restricted_properties={
                    RestrictedProperty(name="$browser", property_type=PropertyDefinition.Type.EVENT)
                },
            )

        assert plan.access.source.kind == PropertySourceKind.JSON
        assert plan.access.source.restricted is True
        assert plan.access.source.has_minmax_index is False
        assert plan.can_use_minmax_index is False
        assert plan.minmax_blocker == PropertyMinmaxBlocker.NO_MINMAX_INDEX

    def test_property_type_resolve_constant_type_uses_property_metadata(self) -> None:
        context, resolved = self._resolve_select("select count() from events where properties.$screen_width < 5")
        comparison = cast(ast.CompareOperation, resolved.where)
        plan = plan_property_comparison(comparison, context)
        assert plan is not None

        assert plan.access.property_type.resolve_constant_type(context) == ast.FloatType(nullable=True)

    def test_property_swapper_assigns_call_types_for_float_and_boolean(self) -> None:
        _, prepared = self._prepare_select("select properties.$screen_width, properties.bool from events")

        float_expr = prepared.select[0]
        bool_expr = prepared.select[1]
        if isinstance(float_expr, ast.Alias):
            float_expr = float_expr.expr
        if isinstance(bool_expr, ast.Alias):
            bool_expr = bool_expr.expr

        assert isinstance(float_expr, ast.Call)
        assert isinstance(float_expr.type, ast.CallType)
        assert float_expr.type.return_type == ast.FloatType(nullable=True)

        assert isinstance(bool_expr, ast.Call)
        assert isinstance(bool_expr.type, ast.CallType)
        assert bool_expr.type.return_type == ast.BooleanType(nullable=True)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_property_types_event(self):
        printed = self._print_select(
            "select properties.$screen_width * properties.$screen_height, properties.bool from events"
        )
        assert printed == self._events_schema_snapshot()

    def test_property_type_override_beats_detected_type(self):
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.EVENT,
            name="ts_like_id",
            defaults={"property_type": "DateTime"},
        )

        def _print(overrides: dict[str, str] | None) -> str:
            query, _ = prepare_and_print_ast(
                parse_select("select properties.ts_like_id from events"),
                HogQLContext(team_id=self.team.pk, enable_select_queries=True, property_type_overrides=overrides),
                "clickhouse",
            )
            return pretty_print_in_tests(query, self.team.pk)

        assert "parseDateTime64BestEffortOrNull" in _print(None)
        overridden = _print({"ts_like_id": "String"})
        assert "parseDateTime64BestEffortOrNull" not in overridden, overridden
        assert "toDateTime" not in overridden, overridden

    @parameterized.expand(
        [
            ("equals", "properties.event_time_prop = ''"),
            ("not_equals", "properties.event_time_prop != ''"),
            ("reversed_equals", "'' = properties.event_time_prop"),
            ("reversed_not_equals", "'' != properties.event_time_prop"),
        ]
    )
    def test_datetime_property_compared_to_empty_string_uses_strings(self, _name: str, comparison: str) -> None:
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.EVENT,
            name="event_time_prop",
            defaults={"property_type": "DateTime"},
        )

        printed = self._print_select(f"select count() from events where {comparison}")

        assert "parseDateTime64BestEffortOrNull" not in printed, printed

    def test_datetime_group_property_compared_to_empty_string_uses_strings(self) -> None:
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.GROUP,
            group_type_index=0,
            name="group_event_time_prop",
            defaults={"property_type": "DateTime"},
        )

        printed = self._print_select("select count() from events where group_0.properties.group_event_time_prop != ''")

        assert "parseDateTime64BestEffortOrNull" not in printed, printed
        assert "toString(" in printed, printed

    @parameterized.expand(
        [
            ("iso_date", "properties.event_time_prop = '2024-01-01'"),
            ("non_iso_timestamp", "properties.event_time_prop = '2024-01-01 0:00:00'"),
            ("non_iso_timestamp_not_equals", "properties.event_time_prop != '2024-01-01 0:00:00'"),
            ("function_argument", "formatDateTime(properties.event_time_prop, '%Y') = ''"),
        ]
    )
    def test_datetime_property_keeps_conversion_unless_compared_to_empty_string(
        self, _name: str, comparison: str
    ) -> None:
        PropertyDefinition.objects.get_or_create(
            team=self.team,
            type=PropertyDefinition.Type.EVENT,
            name="event_time_prop",
            defaults={"property_type": "DateTime"},
        )

        printed = self._print_select(f"select count() from events where {comparison}")

        assert "parseDateTime64BestEffortOrNull" in printed, printed

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_property_types_person_raw(self):
        printed = self._print_select(
            "select properties.tickets, properties.provided_timestamp, properties.$initial_browser from raw_persons"
        )
        assert printed == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_resolve_property_types_person(self):
        printed = self._print_select(
            "select properties.tickets, properties.provided_timestamp, properties.$initial_browser from raw_persons"
        )
        assert printed == self.snapshot

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_resolve_property_types_combined(self):
        printed = self._print_select("select properties.$screen_width * person.properties.tickets from events")
        assert printed == self._events_schema_snapshot()

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_resolve_property_types_event_person_poe_off(self):
        printed = self._print_select("select person.properties.provided_timestamp from events")
        assert printed == self._events_schema_snapshot()

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=True)
    def test_resolve_property_types_event_person_poe_on(self):
        printed = self._print_select("select person.properties.provided_timestamp from events")
        assert printed == self._events_schema_snapshot()

    def test_resolve_property_types_from_qualified_posthog_events(self):
        # Selecting from the qualified `posthog.events` form must produce the same property-type
        # rewriting as the unqualified `events` form — otherwise queries using the qualified form
        # silently miss numeric/boolean casts and DateTime timezone wrapping.
        unqualified = self._print_select("select properties.$screen_width, properties.bool from events")
        qualified = self._print_select("select properties.$screen_width, properties.bool from posthog.events")
        # Both root-level `events` and `posthog.events` resolve to the same EventsTable and print
        # identically, so property-type resolution output should match exactly.
        assert unqualified == qualified

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_group_property_types(self):
        printed = self._print_select("select organization.properties.inty from events")
        assert printed == self._events_schema_snapshot()

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_group_boolean_property_types(self):
        printed = self._print_select(
            """select
            organization.properties.group_boolean = true,
            organization.properties.group_boolean = false,
            organization.properties.group_boolean is null
            from events"""
        )
        assert printed == self._events_schema_snapshot()
        assert (
            "SELECT ifNull(equals(accurateCastOrNull(transform(toString(events__group_0.properties___group_boolean), hogvar, hogvar, NULL), hogvar), 1), 0), ifNull(equals(accurateCastOrNull(transform(toString(events__group_0.properties___group_boolean), hogvar, hogvar, NULL), hogvar), 0), 0), isNull(accurateCastOrNull(transform(toString(events__group_0.properties___group_boolean), hogvar, hogvar, NULL), hogvar))"
            in re.sub(r"%\(hogql_val_\d+\)s", "hogvar", printed)
        )

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_group_types_are_the_same_in_persons_inlined_subselect(self):
        expr = parse_select(
            """select table_a.id from
                    (select
                        events.timestamp as id,
                        organization.properties.group_boolean = true,
                        organization.properties.group_boolean = false,
                        organization.properties.group_boolean is null
                    from events) as table_a
            join persons on table_a.id = persons.id and persons.id in (select
                        events.timestamp as id,
                        organization.properties.group_boolean = true,
                        organization.properties.group_boolean = false,
                        organization.properties.group_boolean is null
                    from events)"""
        )
        query, _ = prepare_and_print_ast(
            expr,
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "clickhouse",
        )
        query = re.sub(r"hogql_val_\d+", "hogql_val", query)
        # We're searching for the two subselects and making sure they are exactly the same
        results = re.findall(
            rf"SELECT toTimeZone\(events\.timestamp.*?WHERE equals\(events\.team_id, {self.team.id}\)\)", query
        )
        assert results[0] == results[1]

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_data_warehouse_person_property_types(self):
        credential = DataWarehouseCredential.objects.create(
            team=self.team, access_key="_accesskey", access_secret="_secret"
        )
        DataWarehouseTable.objects.create(
            team=self.team,
            name="extended_properties",
            columns={
                "string_prop": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)"},
                "int_prop": {"hogql": "IntegerDatabaseField", "clickhouse": "Nullable(Int64)"},
                "bool_prop": {"hogql": "BooleanDatabaseField", "clickhouse": "Nullable(Bool)"},
            },
            credential=credential,
            url_pattern="",
        )

        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="properties.email",
            joining_table_name="extended_properties",
            joining_table_key="string_prop",
            field_name="extended_properties",
        )

        printed = self._print_select(
            "select persons.extended_properties.string_prop, persons.extended_properties.int_prop, persons.extended_properties.bool_prop AS bool_prop from persons WHERE bool_prop = true"
        )

        assert printed == self.snapshot

    @parameterized.expand(
        [
            ("to_float_or_zero", "toFloatOrZero(properties.$screen_width)", "toFloat64OrZero"),
            ("to_int_or_zero", "toIntOrZero(properties.$screen_width)", "toInt64OrZero"),
            ("to_float_or_default", "toFloatOrDefault(properties.$screen_width, 0)", "toFloat64OrDefault"),
            ("to_int_or_default", "toIntOrDefault(properties.$screen_width, 0)", "toInt64OrDefault"),
            ("to_float_or_zero_null_default", "toFloatOrZero(properties.$screen_width ?? '0')", "toFloat64OrZero"),
            ("json_document_coalesce", "JSONLength(coalesce(properties.$screen_width, '[]'))", "JSONLength"),
        ]
    )
    def test_numeric_property_not_double_cast_inside_string_parser(self, _name: str, expr: str, ch_fn: str):
        # toFloat64OrZero/toInt64OrZero/toFloat64OrDefault and the JSON functions require a String first argument.
        # A Numeric property must keep its raw string value here instead of being cast to
        # Float, otherwise ClickHouse raises ILLEGAL_TYPE_OF_ARGUMENT on a Float64 argument.
        # A null default around the property returns it unchanged, so the same holds through it.
        printed = self._print_select(f"select {expr} from events")
        assert "accurateCastOrNull" not in printed
        assert f"{ch_fn}(" in printed

    def test_numeric_property_still_cast_outside_string_parser(self):
        # Without an explicit string parser, a Numeric property is still cast to Float.
        printed = self._print_select("select properties.$screen_width from events")
        assert "accurateCastOrNull" in printed

    def test_numeric_property_cast_when_explicitly_stringified_inside_parser(self):
        # toString resets the suppression, so the inner Numeric property is cast again.
        printed = self._print_select("select toFloatOrZero(toString(properties.$screen_width)) from events")
        assert "toFloat64OrZero(toString(accurateCastOrNull" in printed

    @parameterized.expand(
        [
            ("has", "has(properties.$exception_values, 'x')"),
            ("hasAny", "hasAny(properties.$exception_values, ['x'])"),
            ("hasAll", "hasAll(properties.$exception_values, ['x'])"),
        ]
    )
    def test_exception_array_property_extracted_for_array_membership_functions(self, fn_name: str, expr: str):
        # Legacy $exception_* array properties are stored as a raw JSON String once materialized, so passing the
        # bare column to an array function raises ILLEGAL_TYPE_OF_ARGUMENT. It must first be extracted to
        # Array(String) — the same wrapping property_to_expr applies to typed exception filters.
        with materialized("events", "$exception_values"):
            printed = self._print_select(f"select uuid from events where {expr}")
        # The membership function receives the property extracted to an array, not the bare String column.
        # (The 'Array(String)' type literal is parameterized out by the printer, so match structure instead.)
        assert f"{fn_name}(JSONExtract(ifNull(" in printed
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert "events.properties.`$exception_values`" in printed
            assert "mat_$exception_values" not in printed
        else:
            assert "events.`mat_$exception_values`" in printed
        assert f"{fn_name}(events.`mat_$exception_values`" not in printed

    def test_non_exception_array_property_left_untouched(self):
        # Only the known $exception_* array properties get the wrapping; an ordinary property passed to an
        # array function must be left untouched so we don't change results elsewhere.
        with materialized("events", "$browser"):
            printed = self._print_select("select uuid from events where hasAny(properties.$browser, ['x'])")
        assert "hasAny(JSONExtract(" not in printed

    def _print_select(self, select: str) -> str:
        expr = parse_select(select)
        query, _ = prepare_and_print_ast(
            expr,
            HogQLContext(team_id=self.team.pk, enable_select_queries=True),
            "clickhouse",
        )
        return _normalize_snapshot_sql(pretty_print_in_tests(query, self.team.pk))


class TestJSONExtractToMaterializedColumn(ClickhouseTestMixin, BaseTest):
    def _print_select(self, select: str, restricted_properties: set[RestrictedProperty] | None = None):
        expr = parse_select(select)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True)
        if restricted_properties is not None:
            context.restricted_properties = restricted_properties
        query, _ = prepare_and_print_ast(
            expr,
            context,
            "clickhouse",
        )
        return pretty_print_in_tests(query, self.team.pk)

    def _assert_typed_jsonextract_fallback(self, printed: str) -> None:
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert "JSONExtract" in printed, printed
            assert "events.properties." in printed, printed
            assert "JSONExtractKeysAndValuesRaw" not in printed, printed
        else:
            assert "JSONExtract(events.properties" in printed, printed

    @parameterized.expand(
        [
            ("bare_properties", "select JSONExtractString(properties, '$browser') from events", "events.properties"),
            ("table_alias", "select JSONExtractString(e.properties, '$browser') from events e", "e.properties"),
        ]
    )
    def test_jsonextractstring_rewritten_to_mat_column(self, _name: str, query: str, root: str):
        with materialized("events", "$browser"):
            printed = self._print_select(query)
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert "events_json" in printed, printed
                assert "properties.`$browser`" in printed, printed
                assert "mat_$browser" not in printed, printed
                assert f"toString({root}.`$browser`)" in printed, printed
                assert "JSONExtractString(ifNull(" not in printed, printed
                return

            assert "mat_$browser" in printed, f"Expected mat_$browser in output, got: {printed}"
            assert "JSONExtractString" not in printed, f"Expected no JSONExtractString, got: {printed}"

    def test_jsonextractstring_rewrites_all_calls_in_same_query(self):
        with materialized("events", "$browser"), materialized("events", "$os"):
            printed = self._print_select(
                "select JSONExtractString(properties, '$browser'), JSONExtractString(properties, '$os') from events"
            )
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert "events_json" in printed, printed
                assert "properties.`$browser`" in printed, printed
                assert "properties.`$os`" in printed, printed
                assert "mat_" not in printed, printed
                assert "JSONExtractString(ifNull(" not in printed, printed
                return

            assert "mat_$browser" in printed, printed
            assert "mat_$os" in printed, printed
            assert "JSONExtractString(events.properties" not in printed, printed

    @parameterized.expand(
        [
            ("no_mat_column", "select JSONExtractString(properties, 'some_random_prop_xyz') from events"),
            ("three_args", "select JSONExtractString(properties, '$browser', 'nested') from events"),
            ("non_json_field", "select JSONExtractString(event, '$browser') from events"),
        ]
    )
    def test_jsonextract_not_rewritten(self, _name: str, query: str):
        printed = self._print_select(query)
        assert "mat_" not in printed, f"Expected no mat_ column in output, got: {printed}"

    def test_typed_jsonextract_rewritten_to_matching_typed_mat_column(self):
        with materialized(
            "events",
            "typed_json_float",
            is_nullable=True,
            column_type="Nullable(Float64)",
        ):
            printed = self._print_select(
                "select JSONExtract(properties, 'typed_json_float', 'Nullable(Float64)') from events"
            )
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert "events_json" in printed, printed
                assert "events.properties.typed_json_float" in printed, printed
                assert "JSONExtract(ifNull(" not in printed, printed
                assert "mat_typed_json_float" not in printed, printed
                return

            assert "mat_typed_json_float" in printed, printed
            assert "JSONExtract(events.properties" not in printed, printed

    def test_typed_jsonextract_not_rewritten_for_mismatched_mat_column_type(self):
        with materialized("events", "typed_json_float", is_nullable=True):
            printed = self._print_select(
                "select JSONExtract(properties, 'typed_json_float', 'Nullable(Float64)') from events"
            )
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert "events.properties.typed_json_float" in printed, printed
                assert "JSONExtract(ifNull(" not in printed, printed
                assert "mat_typed_json_float" not in printed, printed
                return

            assert "mat_typed_json_float" not in printed, printed
            self._assert_typed_jsonextract_fallback(printed)

    def test_typed_jsonextract_rewritten_despite_type_spelling_differences(self):
        with materialized("events", "typed_json_dt", column_type="DateTime64(6, 'UTC')"):
            printed = self._print_select(
                "select JSONExtract(properties, 'typed_json_dt', 'DateTime64(6,\\'UTC\\')') from events"
            )
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert "events.properties.typed_json_dt" in printed, printed
                assert "JSONExtract(ifNull(" in printed, printed
                assert "mat_typed_json_dt" not in printed, printed
                return

            assert "mat_typed_json_dt" in printed, printed
            assert "JSONExtract(events.properties" not in printed, printed

    def test_typed_jsonextract_not_rewritten_for_nullability_widening(self):
        # JSONExtract(..., 'String') yields '' for missing keys while a Nullable(String)
        # column yields NULL, so this rewrite would change results despite looking lossless.
        with materialized("events", "$browser", is_nullable=True):
            printed = self._print_select("select JSONExtract(properties, '$browser', 'String') from events")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert "events.properties.`$browser`" in printed, printed
                assert "JSONExtract(ifNull(" not in printed, printed
                assert "mat_" not in printed, printed
                return

            assert "mat_" not in printed, printed

    def test_jsonextractint_rewritten_only_for_new_events_schema(self):
        with materialized("events", "$browser"):
            printed = self._print_select("select JSONExtractInt(properties, '$browser') from events")
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                assert "events.properties.`$browser`" in printed, printed
                assert "JSONExtractInt(ifNull(if(" in printed, printed
                assert "mat_" not in printed, printed
                return

            assert "mat_" not in printed, f"Expected no mat_ column in output, got: {printed}"

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_jsonextract_rewrites_use_json_subcolumns(self):
        printed = self._print_select(
            "select JSONExtractInt(properties, 'metric'), "
            "JSONExtract(properties, 'score', 'Nullable(Float64)'), "
            "JSONExtractString(properties, 'email') "
            "from events"
        )

        assert "events_json" in printed, printed
        assert "events.properties.metric" in printed, printed
        assert "events.properties.score" in printed, printed
        assert "events.properties.email" in printed, printed
        assert "JSONExtractInt(ifNull(" in printed, printed
        assert "JSONExtract(ifNull(" not in printed, printed
        assert "JSONExtractString(ifNull(" not in printed, printed
        assert "toJSONString(events.properties)" not in printed, printed
        assert "CAST(events.properties.email, 'Nullable(String)')" in printed, printed

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_nested_jsonextractstring_runs_on_the_property_text(self):
        printed = self._print_select("select JSONExtractString(properties, 'metadata', 'score') from events")

        assert (
            "JSONExtractString(ifNull(CAST(events.properties.metadata, 'Nullable(String)'), ''), %(hogql_val_0)s)"
            in printed
        ), printed
        assert "isValidJSON" not in printed, printed
        assert "JSONExtractKeysAndValuesRaw" not in printed, printed

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_jsonextract_non_nullable_type_uses_default(self):
        printed = self._print_select("select JSONExtract(properties, 'score', 'Float64') from events")

        assert "events.properties.score" in printed, printed
        assert "JSONExtract(ifNull(" not in printed, printed
        assert "JSONExtractKeysAndValuesRaw" not in printed, printed

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_jsonextract_array_reads_the_property_text(self):
        printed = self._print_select(
            "select JSONExtract(ifNull(properties.arr_field, '[]'), 'Array(String)') from events"
        )

        assert "events_json" in printed, printed
        assert "JSONExtract(ifNull(CAST(events.properties.arr_field, 'Nullable(String)')," in printed, printed
        assert "accurateCastOrNull(events.properties.arr_field, 'Array" not in printed, printed

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_new_events_schema_jsonextract_respects_restricted_properties(self):
        printed = self._print_select(
            "select JSONExtractInt(properties, 'secret'), "
            "JSONExtract(properties, 'secret', 'Nullable(Float64)'), "
            "JSONExtractString(properties, 'email'), "
            "JSONHas(properties, 'secret') "
            "from events",
            restricted_properties={
                RestrictedProperty(name="secret", property_type=PropertyDefinition.Type.EVENT),
                RestrictedProperty(name="email", property_type=PropertyDefinition.Type.EVENT),
            },
        )

        assert "events.properties.secret" not in printed, printed
        assert "events.properties.email" not in printed, printed
        assert "JSONDropKeys" not in printed, printed
        assert "JSONExtractKeysAndValuesRaw" not in printed, printed

    @parameterized.expand(
        [
            ("int", "JSONExtractInt(properties, 'metric')", "Int64", "0"),
            ("uint", "JSONExtractUInt(properties, 'metric')", "UInt64", "0"),
            ("float", "JSONExtractFloat(properties, 'metric')", "Float64", "0.0"),
            ("bool", "JSONExtractBool(properties, 'flag')", "Bool", "0"),
        ]
    )
    def test_scalar_jsonextract_reads_json_subcolumns_without_parsing(
        self, _name: str, expression: str, _cast_type: str, _default_value: str
    ):
        printed = self._print_select(f"select {expression} from events")
        if not settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert "events.properties." not in printed, printed
            return

        property_name = "flag" if "flag" in expression else "metric"
        assert f"events.properties.{property_name}" in printed, printed
        # Integer extraction keeps ClickHouse's parser on the serialized value; the other functions read the subcolumn.
        parses = _name in ("int", "uint")
        assert (f"{expression.split('(', 1)[0]}(ifNull(" in printed) == parses, printed
        assert "JSONExtractKeysAndValuesRaw" not in printed, printed

    def test_scalar_jsonextract_preserves_clickhouse_coercions(self):
        for tag, value in (
            ("boolean", True),
            ("float", 1.5),
            ("integer", 2),
            ("numeric_string", "2.5"),
            ("string", "true"),
        ):
            _create_event(
                team=self.team,
                distinct_id=tag,
                event="jsonextract",
                properties={"tag": tag, "value": value},
            )
        flush_persons_and_events()

        response = execute_hogql_query(
            "SELECT properties.tag, JSONExtractInt(properties, 'value'), "
            "JSONExtractBool(properties, 'value'), JSONExtractFloat(properties, 'value') FROM events "
            "WHERE event = 'jsonextract' ORDER BY properties.tag",
            team=self.team,
        )

        assert response.results == [
            ("boolean", 0, 1, 0.0),
            ("float", 1, 0, 1.5),
            ("integer", 2, 1, 2.0),
            ("numeric_string", 2, 0, 2.5),
            ("string", 0, 0, 0.0),
        ]
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert response.clickhouse is not None
            assert "events.properties.value" in response.clickhouse
            assert "JSONExtractKeysAndValuesRaw" not in response.clickhouse

    def test_jsonextractraw_list_property_preserves_missing_default(self):
        _create_event(
            team=self.team,
            distinct_id="array-set",
            event="jsonextract-array",
            properties={"tag": "set", "$exception_types": ["TypeError"]},
        )
        _create_event(
            team=self.team,
            distinct_id="array-missing",
            event="jsonextract-array",
            properties={"tag": "missing"},
        )
        flush_persons_and_events()

        response = execute_hogql_query(
            "SELECT properties.tag, JSONExtractRaw(properties, '$exception_types') FROM events "
            "WHERE event = 'jsonextract-array' ORDER BY properties.tag",
            team=self.team,
        )

        assert response.results == [("missing", ""), ("set", '["TypeError"]')]
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert response.clickhouse is not None
            assert "events.properties.`$exception_types`" in response.clickhouse
            assert "JSONExtractKeysAndValuesRaw" not in response.clickhouse

    def _seed_edge_case_events(self):
        _create_event(
            team=self.team,
            distinct_id="u_set",
            event="pageview",
            properties={"$browser": "Chrome", "tag": "set"},
        )
        _create_event(
            team=self.team,
            distinct_id="u_empty",
            event="pageview",
            properties={"$browser": "", "tag": "empty"},
        )
        _create_event(
            team=self.team,
            distinct_id="u_null_str",
            event="pageview",
            properties={"$browser": "null", "tag": "null_str"},
        )
        _create_event(
            team=self.team,
            distinct_id="u_json_null",
            event="pageview",
            properties={"$browser": None, "tag": "json_null"},
        )
        _create_event(
            team=self.team,
            distinct_id="u_unset",
            event="pageview",
            properties={"tag": "unset"},
        )
        flush_persons_and_events()

    def _run_and_collect(
        self, extract_expr: str = "JSONExtractString(properties, '$browser')"
    ) -> tuple[dict[str, Any], str]:
        hogql = f"SELECT properties.tag, {extract_expr} FROM events WHERE event = 'pageview' ORDER BY properties.tag"
        response = execute_hogql_query(hogql, team=self.team)
        assert response.results is not None
        values = {row[0]: row[1] for row in response.results}
        return values, response.clickhouse or ""

    def test_rewrite_value_semantics_no_mat_column(self):
        self._seed_edge_case_events()
        values, sql = self._run_and_collect()
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert "events_json" in sql, sql
            assert "events.properties.`$browser`" in sql, sql
            assert "JSONExtractString(ifNull(if(notEquals(toJSONString(" not in sql, sql
            assert "mat_$browser" not in sql, sql
        else:
            assert "JSONExtractString(events.properties" in sql, sql
            assert "mat_$browser" not in sql, sql
        # JSONExtractString returns '' for JSON null (type mismatch), not 'null'.
        # Only JSONExtractRaw returns the literal string 'null' for JSON null.
        assert values == {"set": "Chrome", "empty": "", "null_str": "null", "json_null": "", "unset": ""}

    def test_rewrite_value_semantics_non_nullable_mat_column(self):
        self._seed_edge_case_events()
        with materialized("events", "$browser", is_nullable=False):
            values, sql = self._run_and_collect()
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert "events_json" in sql, sql
            assert "events.properties.`$browser`" in sql, sql
            assert "mat_$browser" not in sql, sql
            assert values == {"set": "Chrome", "empty": "", "null_str": "null", "json_null": "", "unset": ""}
            return

        assert "JSONExtractString(events.properties" not in sql, sql
        assert "mat_$browser" in sql, sql
        # Rewritten call goes through the standard property-access path, so the mat
        # column is wrapped in nullIf(nullIf(col, ''), 'null') — same as properties.$x.
        assert "nullIf(nullIf(events.`mat_$browser`" in sql, sql
        assert values == {"set": "Chrome", "empty": None, "null_str": None, "json_null": None, "unset": None}

    def test_rewrite_value_semantics_nullable_mat_column(self):
        self._seed_edge_case_events()
        with materialized("events", "$browser", is_nullable=True):
            values, sql = self._run_and_collect()
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert "events_json" in sql, sql
            assert "events.properties.`$browser`" in sql, sql
            assert "mat_$browser" not in sql, sql
            assert values == {"set": "Chrome", "empty": "", "null_str": "null", "json_null": "", "unset": ""}
            return

        assert "JSONExtractString(events.properties" not in sql, sql
        assert "mat_$browser" in sql, sql
        assert values == {"set": "Chrome", "empty": "", "null_str": "null", "json_null": None, "unset": None}

    @parameterized.expand([("non_nullable", False), ("nullable", True)])
    def test_jsonextractstring_preserves_function_semantics_with_mat_columns(self, _name: str, is_nullable: bool):
        self._seed_edge_case_events()
        with materialized("events", "$browser", is_nullable=is_nullable):
            extract_values, _ = self._run_and_collect("JSONExtractString(properties, '$browser')")
            access_values, _ = self._run_and_collect("properties.$browser")
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert extract_values == {
                "set": "Chrome",
                "empty": "",
                "null_str": "null",
                "json_null": "",
                "unset": "",
            }
            assert extract_values != access_values
        else:
            assert extract_values == access_values


_JSON_SCHEMA_PARITY_TEXT = st.text(alphabet=st.characters(blacklist_categories=["Cc", "Cs"]), max_size=20)

_JSON_SCHEMA_PARITY_PROPERTIES: st.SearchStrategy[dict[str, object]] = st.fixed_dictionaries(
    {
        "dynamic_value": st.one_of(
            st.booleans(),
            st.integers(min_value=-1000, max_value=1000),
            _JSON_SCHEMA_PARITY_TEXT,
        )
    },
    optional={
        "$browser": st.one_of(st.none(), st.sampled_from(["", "null", "Chrome", "Firefox"])),
    },
)


@pytest.mark.skipif(
    not settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA,
    reason="requires both event tables created by the new-schema CI variant (#63448)",
)
class TestEventsSchemaStorageSemantics(ClickhouseTestMixin, HypothesisDjangoTestCase, BaseTest):
    def _query_properties(self, event_uuid: str, use_new_events_schema: bool) -> tuple[Any, ...]:
        response = execute_hogql_query(
            "SELECT properties.dynamic_value, properties.$browser, JSONHas(properties, '$browser'), "
            "toJSONString(properties.$browser) "
            f"FROM events WHERE uuid = '{event_uuid}'",
            team=self.team,
            modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.DISABLED),
            context=HogQLContext(
                team_id=self.team.pk,
                enable_select_queries=True,
                use_new_events_schema=use_new_events_schema,
            ),
        )
        assert response.results is not None
        assert len(response.results) == 1
        return response.results[0]

    @given(properties=_JSON_SCHEMA_PARITY_PROPERTIES)
    @example(properties={"dynamic_value": "value"})
    @example(properties={"dynamic_value": "\\"})
    @example(properties={"dynamic_value": '"'})
    @example(properties={"dynamic_value": "é"})
    @example(properties={"dynamic_value": "value", "$browser": None})
    @example(properties={"dynamic_value": "value", "$browser": ""})
    @example(properties={"dynamic_value": "value", "$browser": "null"})
    @hypothesis_settings(
        max_examples=10,
        deadline=None,
        suppress_health_check=[HealthCheck.differing_executors],
    )
    def test_property_results_match_each_schema_storage_semantics(self, properties: dict[str, object]) -> None:
        event_uuid = _create_event(
            team=self.team,
            distinct_id="schema-parity",
            event="schema-parity",
            properties=properties,
        )
        flush_persons_and_events()

        legacy = self._query_properties(event_uuid, use_new_events_schema=False)
        native = self._query_properties(event_uuid, use_new_events_schema=True)

        value = properties["dynamic_value"]
        encoded = json.dumps(value, ensure_ascii=False)
        assert native[0] == (value if isinstance(value, str) else encoded)
        assert legacy[0] == (encoded[1:-1] if isinstance(value, str) else encoded)

        browser = properties.get("$browser")
        assert native[1] == (browser or None)
        assert native[3] == (json.dumps(browser) if browser else None)

        if browser in (None, ""):
            assert native[2] == 0
        else:
            assert native[2] == legacy[2]


_RUNTIME_JSON_KEY_SELECT = (
    "SELECT JSONExtractString(properties, properties.k), JSONHas(properties, properties.k), "
    "JSONType(properties, properties.k), JSONExtractRaw(properties, concat('sec', 'ret')), "
    "arrayMap(key -> JSONExtractString(properties, key), ['a', 'secret']), "
    "JSONExtractString(properties, '$set', concat('em', 'ail')), "
    "JSONExtractString(properties, concat('$', 'set'), 'email'), JSONLength(properties, concat('$', 'set')), "
    "JSONHas(properties, concat('$', 'set'))"
)


# A @given test runs setUp outside the per-test transaction, so the team it creates stays until the class ends and
# collides with the team that the next test in the same class creates. Keep @given tests out of this class.
@pytest.mark.skipif(
    not settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA,
    reason="requires both event tables created by the new-schema CI variant (#63448)",
)
class TestEventsSchemaPropertyParity(ClickhouseTestMixin, BaseTest):
    def test_feature_flag_interfaces_work_across_event_schemas(self) -> None:
        native_uuid = _create_event(
            team=self.team,
            distinct_id="native-flags",
            event="schema-parity",
            properties={
                "$active_feature_flags": ["false-variant", "only-in-array", "secret"],
                "$feature_flags": {
                    "checkout": "true",
                    "disabled": False,
                    "false-variant": "false",
                    "only-in-map": "true",
                    "secret": "false",
                    "variant": "control",
                },
            },
        )
        empty_uuid = _create_event(
            team=self.team,
            distinct_id="native-empty-flags",
            event="schema-parity",
            properties={"$active_feature_flags": [], "$feature_flags": {"checkout": "true"}},
        )
        inactive_uuid = _create_event(
            team=self.team,
            distinct_id="native-inactive-flags",
            event="schema-parity",
            properties={"$feature_flags": {"disabled": False}},
        )
        restricted_only_uuid = _create_event(
            team=self.team,
            distinct_id="native-restricted-flags",
            event="schema-parity",
            properties={"$active_feature_flags": ["secret"], "$feature_flags": {"secret": "false"}},
        )
        sdk_uuid = _create_event(
            team=self.team,
            distinct_id="sdk-flags",
            event="schema-parity",
            properties={
                "$feature/checkout": True,
                "$feature/disabled": False,
                "$feature/variant": "control",
                "$feature/named-false": "false",
                "$active_feature_flags": ["checkout", "variant", "named-false"],
            },
        )
        flush_persons_and_events()

        def json_function_reads(use_new_events_schema: bool) -> tuple[list[Any] | None, list[Any] | None]:
            context = HogQLContext(
                team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=use_new_events_schema
            )
            reads = execute_hogql_query(
                "SELECT arraySort(JSONExtractArrayRaw(properties, '$active_feature_flags')), "
                "JSONLength(properties, '$active_feature_flags'), JSONType(properties, '$active_feature_flags'), "
                "JSONExtractBool(properties, '$feature/checkout'), JSONExtractBool(properties, '$feature/disabled'), "
                "JSONExtractBool(properties, '$feature/named-false'), JSONType(properties, '$feature/named-false'), "
                "JSONType(properties, '$feature/checkout'), JSONExtractRaw(properties, '$feature/disabled'), "
                "JSONExtractString(toString(properties), '$feature/variant'), "
                "arraySort(JSONExtractArrayRaw(toString(properties), '$active_feature_flags')) "
                f"FROM events WHERE uuid = '{sdk_uuid}'",
                team=self.team,
                context=context,
            )
            exploded = execute_hogql_query(
                "SELECT arrayJoin(JSONExtractArrayRaw(properties, '$active_feature_flags')) AS flag "
                f"FROM events WHERE uuid = '{sdk_uuid}' ORDER BY flag",
                team=self.team,
                context=context,
            )
            return reads.results, exploded.results

        active_flags = ['"checkout"', '"named-false"', '"variant"']
        native_json_reads = json_function_reads(use_new_events_schema=True)
        assert native_json_reads == json_function_reads(use_new_events_schema=False)
        assert native_json_reads == (
            [(active_flags, 3, "Array", 1, 0, 0, "String", "Bool", "false", "control", active_flags)],
            [(flag,) for flag in active_flags],
        )

        native = execute_hogql_query(
            "SELECT properties.`$feature/checkout`, properties.`$feature/variant`, "
            "properties.$feature_flags.checkout, JSONHas(properties, '$feature_flags', 'checkout'), "
            "properties.$active_feature_flags, properties.$active_feature_flags.1, "
            "JSONHas(properties, '$active_feature_flags', 99), "
            "toJSONString(properties.`$feature/variant`), JSONExtractString(properties, '$feature/variant'), "
            "properties.`$feature/false-variant`, properties.$feature_flags.`false-variant`, "
            "properties.`$feature/disabled`, properties.$feature_flags "
            f"FROM events WHERE uuid = '{native_uuid}'",
            team=self.team,
            context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=True),
        )

        assert native.results is not None
        assert native.results[0][:4] == ("true", "control", "true", 1)
        assert json.loads(native.results[0][4]) == ["checkout", "false-variant", "only-in-map", "secret", "variant"]
        assert native.results[0][5] == "checkout"
        assert native.results[0][6] == 0
        assert native.results[0][7:12] == ('"control"', "control", "false", "false", "false")
        assert json.loads(native.results[0][12]) == {
            "checkout": "true",
            "disabled": "false",
            "false-variant": "false",
            "only-in-map": "true",
            "secret": "false",
            "variant": "control",
        }

        operators = execute_hogql_query(
            "SELECT properties.$active_feature_flags IN ('only-in-map', 'missing'), "
            "properties.$active_feature_flags NOT IN ('checkout'), "
            "properties.$active_feature_flags ILIKE 'vari%', "
            "multiSearchAnyCaseInsensitive(properties.$active_feature_flags, ['ONLY-IN']) > 0, "
            "properties.$active_feature_flags = 'false-variant', properties.$active_feature_flags = 'disabled', "
            "properties.`$feature/false-variant` = 'false', properties.`$feature/disabled` = 'false' "
            f"FROM events WHERE uuid = '{native_uuid}'",
            team=self.team,
            context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=True),
        )
        assert operators.results == [(1, 0, 1, 1, 1, 0, 1, 1)]

        restricted_context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=True)
        restricted_context.restricted_properties = {
            RestrictedProperty(name="$feature/secret", property_type=PropertyDefinition.Type.EVENT)
        }
        restricted = execute_hogql_query(
            "SELECT properties, JSONHas(properties, '$feature_flags', concat('sec', 'ret')), "
            "properties.$active_feature_flags, toJSONString(if(1, properties, properties)) "
            f"FROM events WHERE uuid = '{native_uuid}'",
            team=self.team,
            context=restricted_context,
        )
        assert restricted.results is not None
        restricted_document = json.loads(restricted.results[0][0])
        # The masked document is a String, so toJSONString quotes it, as it quotes the legacy String column.
        assert json.loads(json.loads(restricted.results[0][3])) == restricted_document
        assert "$feature_flags" not in restricted_document
        # The fixture sends "true" as a string, which the cleaner stores as `$true`, so it comes back as a string.
        assert {key: value for key, value in restricted_document.items() if key.startswith("$feature/")} == {
            "$feature/checkout": "true",
            "$feature/disabled": False,
            "$feature/false-variant": "false",
            "$feature/only-in-map": "true",
            "$feature/variant": "control",
        }
        assert restricted_document["$active_feature_flags"] == ["checkout", "false-variant", "only-in-map", "variant"]
        assert restricted.results[0][1] == 0
        assert json.loads(restricted.results[0][2]) == ["checkout", "false-variant", "only-in-map", "variant"]

        restricted_only = execute_hogql_query(
            "SELECT properties.$active_feature_flags, properties.$active_feature_flags != null, "
            "JSONHas(properties, '$active_feature_flags') "
            f"FROM events WHERE uuid = '{restricted_only_uuid}'",
            team=self.team,
            context=restricted_context,
        )
        assert restricted_only.results == [(None, 0, 0)]

        empty = execute_hogql_query(
            "SELECT properties.$active_feature_flags, properties.$active_feature_flags != null, "
            "JSONHas(properties, '$active_feature_flags') "
            f"FROM events WHERE uuid = '{empty_uuid}'",
            team=self.team,
            context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=True),
        )
        assert empty.results == [('["checkout"]', 1, 1)]

        inactive = execute_hogql_query(
            "SELECT properties.$active_feature_flags, properties.$active_feature_flags != null, "
            "JSONHas(properties, '$active_feature_flags') "
            f"FROM events WHERE uuid = '{inactive_uuid}'",
            team=self.team,
            context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=True),
        )
        assert inactive.results == [("[]", 1, 1)]

    def test_sdk_flag_properties_read_the_same_on_both_schemas(self) -> None:
        sdk_uuid = _create_event(
            team=self.team,
            distinct_id="sdk-flags",
            event="schema-parity",
            properties={
                "$browser": "Firefox",
                "$feature/checkout": True,
                "$feature/disabled": False,
                "$feature/variant": "control",
                "$feature/named-false": "false",
                "$feature/named-true": "true",
                "$active_feature_flags": ["checkout", "variant", "named-false", "named-true"],
            },
        )
        flag_uuid = _create_event(
            team=self.team,
            distinct_id="flag-reads",
            event="schema-parity",
            properties={
                "$feature/checkout": True,
                "$feature/disabled": False,
                "$feature/variant": "control",
                "$feature/named-true": "true",
                "$feature/empty": "",
                "$feature/a.b": "dotted",
                "$feature/a%2Eb": "escaped",
                "$feature/it`s": "tick",
            },
        )
        for properties in ({"$feature/variant": ""}, {}):
            _create_event(team=self.team, distinct_id="flag-reads", event="schema-parity", properties=properties)
        flush_persons_and_events()

        query = (
            "SELECT properties, toString(properties), arraySort(JSONExtractKeys(properties)), "
            "JSONLength(properties, '$active_feature_flags'), "
            "arraySort(JSONExtractArrayRaw(properties, '$active_feature_flags')), "
            "JSONExtractBool(properties, '$feature/checkout'), JSONExtractBool(properties, '$feature/named-true'), "
            "JSONExtractRaw(properties, '$feature/named-true'), JSONType(properties, '$feature/named-false'), "
            "JSONType(properties, '$feature/disabled'), JSONExtractString(properties, '$feature/variant'), "
            "properties.`$feature/named-true`, properties.`$feature/checkout`, "
            "arraySort(JSONExtractArrayRaw(toString(properties), '$active_feature_flags')) "
            f"FROM events WHERE uuid = '{sdk_uuid}'"
        )
        exploded_query = (
            "SELECT arrayJoin(JSONExtractArrayRaw(properties, '$active_feature_flags')) AS flag "
            f"FROM events WHERE uuid = '{sdk_uuid}' ORDER BY flag"
        )

        def read(use_new_events_schema: bool) -> tuple[dict[str, Any], dict[str, Any], tuple[Any, ...], list[Any]]:
            context = HogQLContext(
                team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=use_new_events_schema
            )
            reads = execute_hogql_query(query, team=self.team, context=context)
            exploded = execute_hogql_query(exploded_query, team=self.team, context=context)
            assert reads.results is not None and exploded.results is not None
            document = json.loads(reads.results[0][0])
            document["$active_feature_flags"] = sorted(document["$active_feature_flags"])
            stringified = json.loads(reads.results[0][1])
            stringified["$active_feature_flags"] = sorted(stringified["$active_feature_flags"])
            return document, stringified, tuple(reads.results[0][2:]), exploded.results

        native = read(use_new_events_schema=True)
        assert native == read(use_new_events_schema=False)
        active_flags = ['"checkout"', '"named-false"', '"named-true"', '"variant"']
        assert native[0] == {
            "$browser": "Firefox",
            "$feature/checkout": True,
            "$feature/disabled": False,
            "$feature/variant": "control",
            "$feature/named-false": "false",
            "$feature/named-true": "true",
            "$active_feature_flags": ["checkout", "named-false", "named-true", "variant"],
        }
        assert native[2] == (
            [
                "$active_feature_flags",
                "$browser",
                "$feature/checkout",
                "$feature/disabled",
                "$feature/named-false",
                "$feature/named-true",
                "$feature/variant",
            ],
            4,
            active_flags,
            1,
            0,
            '"true"',
            "String",
            "Bool",
            "control",
            "true",
            "true",
            active_flags,
        )
        assert native[3] == [(flag,) for flag in active_flags]

        def read_flags(
            query: str, use_new_events_schema: bool, restricted: set[str] | None = None
        ) -> tuple[list[Any], list[str]]:
            context = HogQLContext(
                team_id=self.team.pk,
                enable_select_queries=True,
                use_new_events_schema=use_new_events_schema,
                restricted_properties={
                    RestrictedProperty(name=name, property_type=PropertyDefinition.Type.EVENT)
                    for name in restricted or ()
                },
            )
            response = execute_hogql_query(
                query,
                team=self.team,
                context=context,
                modifiers=HogQLQueryModifiers(
                    materializationMode=MaterializationMode.DISABLED, propertyGroupsMode=PropertyGroupsMode.DISABLED
                ),
            )
            assert response.results is not None and response.types is not None
            return response.results, [column[1] for column in response.types]

        flag_reads = (
            "SELECT properties.`$feature/variant`, properties.`$feature/named-true`, properties.`$feature/checkout`, "
            "properties.`$feature/empty`, properties.`$feature/missing`, properties.`$feature/a.b`, "
            "JSONExtractString(properties, '$feature/a%2Eb'), properties.`$feature/it``s`, "
            "properties.`$feature/variant` = 'control', properties.`$feature/named-true` = 'true', "
            "properties.`$feature/checkout` IN ('true', 'other'), properties.`$feature/disabled` != 'false', "
            "properties.`$feature/variant` NOT IN ('test'), properties.`$feature/empty` != 'x', "
            "properties.`$feature/missing` != 'x', properties.`$feature/missing` NOT IN ('x'), "
            "properties.`$feature/a.b` = 'dotted', properties.`$feature/it``s` = 'tick', "
            "JSONHas(properties, '$feature/empty'), JSONHas(properties, '$feature/missing') "
            f"FROM events WHERE uuid = '{flag_uuid}'"
        )
        native_flags = read_flags(flag_reads, use_new_events_schema=True)
        assert native_flags == read_flags(flag_reads, use_new_events_schema=False)
        assert native_flags[0] == [
            ("control", "true", "true", "", None, "dotted", "escaped", "tick", 1, 1, 1, 0, 1, 1, 1, 1, 1, 1, 1, 0)
        ]

        breakdown = (
            "SELECT properties.`$feature/variant` AS variant, count() FROM events "
            "WHERE distinct_id = 'flag-reads' GROUP BY variant ORDER BY variant"
        )
        native_breakdown = read_flags(breakdown, use_new_events_schema=True)
        assert native_breakdown == read_flags(breakdown, use_new_events_schema=False)
        assert native_breakdown[0] == [("", 1), ("control", 1), (None, 1)]

        missing_flag = (
            f"SELECT count() FROM events WHERE uuid = '{flag_uuid}' AND properties.`$feature/$ai_trace_id` != ''"
        )
        for use_new_events_schema in (True, False):
            assert read_flags(missing_flag, use_new_events_schema)[0] == [(1,)]

        # A join constraint keeps the NULL of a missing flag, so `!=` drops the row there.
        join_on_flag = (
            "SELECT f.event FROM events e JOIN events f ON e.uuid = f.uuid AND e.properties.`$feature/{flag}` != 'x' "
            f"WHERE e.uuid = '{flag_uuid}'"
        )
        for use_new_events_schema in (True, False):
            assert [
                read_flags(join_on_flag.format(flag=flag), use_new_events_schema)[0] for flag in ("variant", "missing")
            ] == [[("schema-parity",)], []], use_new_events_schema

        restricted_reads = (
            "SELECT properties.`$feature/variant`, properties.`$feature/variant` = 'control', "
            "properties.`$feature/variant` != 'control', properties.`$feature/a.b`, properties.`$feature/a.b` = 'dotted' "
            f"FROM events WHERE uuid = '{flag_uuid}'"
        )
        restricted = {"$feature/variant", "$feature/a"}
        native_restricted = read_flags(restricted_reads, use_new_events_schema=True, restricted=restricted)[0][0]
        legacy_restricted = read_flags(restricted_reads, use_new_events_schema=False, restricted=restricted)[0][0]
        assert native_restricted[:3] == legacy_restricted[:3] == (None, 0, 1)
        # A comparison of `$feature/a.b` sees the flag exactly when its read does.
        assert native_restricted[4] == (native_restricted[3] == "dotted")

    def test_moved_mutation_properties_read_the_same_on_both_schemas(self) -> None:
        event_uuid = _create_event(
            team=self.team,
            distinct_id="moved-properties",
            event="$identify",
            properties={
                "$set": {"email": "user@example.com", "plan": {"tier": "pro"}},
                "$set_once": {"initial_referrer": "https://example.com", "is_beta": True},
                "$unset": ["old_key"],
                "$sdk_debug_replay_flushed_size": 42,
                "$browser": "Firefox",
            },
        )
        flush_persons_and_events()

        query = (
            "SELECT properties.$set.email, JSONExtractString(properties, '$set', 'email'), "
            "JSONHas(properties, '$set'), JSONHas(properties, '$set', 'plan', 'tier'), "
            "properties.$set_once.initial_referrer, properties.$set.plan.tier, JSONLength(properties, '$set'), "
            "JSONType(properties, '$unset'), JSONExtractKeys(properties, '$set'), "
            "JSONExtractArrayRaw(properties, '$unset'), toFloat(properties.$sdk_debug_replay_flushed_size), "
            "properties.$sdk_debug_replay_flushed_size, properties.$browser, JSONExtractRaw(properties, '$set'), "
            "properties.$unset, JSONExtractKeysAndValuesRaw(properties, '$set') "
            f"FROM events WHERE uuid = '{event_uuid}' AND properties.$set.email = 'user@example.com'"
        )
        for use_new_events_schema in (False, True):
            response = execute_hogql_query(
                query,
                team=self.team,
                context=HogQLContext(
                    team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=use_new_events_schema
                ),
            )
            assert response.results == [
                (
                    "user@example.com",
                    "user@example.com",
                    1,
                    1,
                    "https://example.com",
                    "pro",
                    2,
                    "Array",
                    ["email", "plan"],
                    ['"old_key"'],
                    42.0,
                    "42",
                    "Firefox",
                    '{"email":"user@example.com","plan":{"tier":"pro"}}',
                    '["old_key"]',
                    [("email", '"user@example.com"'), ("plan", '{"tier":"pro"}')],
                )
            ], use_new_events_schema

        document_query = (
            "SELECT properties, toString(properties), arraySort(JSONExtractKeys(properties)), "
            "(SELECT properties.$set.email FROM (SELECT * FROM events WHERE uuid = {uuid})) "
            f"FROM events WHERE uuid = '{event_uuid}'"
        ).replace("{uuid}", f"'{event_uuid}'")
        restricted_plan = {RestrictedProperty(name="$set.plan", property_type=PropertyDefinition.Type.EVENT)}
        documents: dict[tuple[bool, bool], tuple[Any, ...]] = {}
        for use_new_events_schema in (False, True):
            for with_restriction in (False, True):
                context = HogQLContext(
                    team_id=self.team.pk,
                    enable_select_queries=True,
                    use_new_events_schema=use_new_events_schema,
                    restricted_properties=restricted_plan if with_restriction else set(),
                )
                response = execute_hogql_query(document_query, team=self.team, context=context)
                assert response.results is not None
                document, stringified, keys, from_subquery = response.results[0]
                documents[(use_new_events_schema, with_restriction)] = (
                    json.loads(document),
                    json.loads(stringified),
                    keys,
                    from_subquery,
                )
        assert documents[(True, False)] == documents[(False, False)]
        assert documents[(True, True)] == documents[(False, True)]
        assert documents[(True, False)] == (
            {
                "$set": {"email": "user@example.com", "plan": {"tier": "pro"}},
                "$set_once": {"initial_referrer": "https://example.com", "is_beta": True},
                "$unset": ["old_key"],
                "$sdk_debug_replay_flushed_size": 42,
                "$browser": "Firefox",
            },
            {
                "$set": {"email": "user@example.com", "plan": {"tier": "pro"}},
                "$set_once": {"initial_referrer": "https://example.com", "is_beta": True},
                "$unset": ["old_key"],
                "$sdk_debug_replay_flushed_size": 42,
                "$browser": "Firefox",
            },
            ["$browser", "$sdk_debug_replay_flushed_size", "$set", "$set_once", "$unset"],
            "user@example.com",
        )
        assert documents[(True, True)][0]["$set"] == {"email": "user@example.com"}

        # One call per registered JSON function, so a newly registered function fails here until native reads the
        # moved key. isValidJSON and JSONArrayLength take no key path.
        moved_key_calls = {
            "JSONHas": "JSONHas(properties, '$set', 'email')",
            "JSONLength": "JSONLength(properties, '$set')",
            "JSONType": "JSONType(properties, '$set')",
            "JSONExtract": "JSONExtract(properties, '$set', 'email', 'String')",
            "JSONExtractUInt": "JSONExtractUInt(properties, '$sdk_debug_replay_flushed_size')",
            "JSONExtractInt": "JSONExtractInt(properties, '$sdk_debug_replay_flushed_size')",
            "JSONExtractFloat": "JSONExtractFloat(properties, '$sdk_debug_replay_flushed_size')",
            "JSONExtractBool": "JSONExtractBool(properties, '$set_once', 'is_beta')",
            "JSONExtractString": "JSONExtractString(properties, '$set', 'email')",
            "JSONExtractKeys": "JSONExtractKeys(properties, '$set')",
            "JSONExtractRaw": "JSONExtractRaw(properties, '$set', 'plan')",
            "JSONExtractArrayRaw": "JSONExtractArrayRaw(properties, '$unset')",
            "JSONExtractKeysAndValues": "JSONExtractKeysAndValues(properties, '$set_once', 'String')",
            "JSONExtractKeysAndValuesRaw": "JSONExtractKeysAndValuesRaw(properties, '$set_once')",
            "JSON_VALUE": "JSON_VALUE(properties, '$.\"$set\".email')",
        }
        assert set(moved_key_calls) | {"isValidJSON", "JSONArrayLength"} == set(JSON_FUNCTIONS)
        legacy_row, native_row = (
            execute_hogql_query(
                f"SELECT {', '.join(moved_key_calls.values())} FROM events WHERE uuid = '{event_uuid}'",
                team=self.team,
                context=HogQLContext(
                    team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=use_new_events_schema
                ),
            ).results[0]
            for use_new_events_schema in (False, True)
        )
        assert all(legacy_row), legacy_row
        assert native_row == legacy_row

        for restricted_name, restricted_query, expected in (
            (
                "$set",
                "SELECT properties.$set.email, JSONExtractRaw(properties, '$set'), JSONHas(properties, '$set'), "
                "JSONLength(properties, '$set'), JSONExtractKeys(properties, '$set'), "
                "properties.$set_once.initial_referrer, JSON_VALUE(properties, '$.\"$set\".email')",
                (None, "", 0, 0, [], "https://example.com", ""),
            ),
            (
                "$set.plan",
                "SELECT properties.$set.email, JSONExtractString(properties, '$set', 'email'), "
                "JSONExtractRaw(properties, '$set'), JSONHas(properties, '$set', 'plan'), "
                "JSONLength(properties, '$set'), properties.$set.plan.tier",
                ("user@example.com", "user@example.com", '{"email":"user@example.com"}', 0, 1, None),
            ),
        ):
            restricted_context = HogQLContext(
                team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=True
            )
            restricted_context.restricted_properties = {
                RestrictedProperty(name=restricted_name, property_type=PropertyDefinition.Type.EVENT)
            }
            restricted = execute_hogql_query(
                f"{restricted_query} FROM events WHERE uuid = '{event_uuid}'",
                team=self.team,
                context=restricted_context,
            )
            assert restricted.results == [expected], restricted_name

    def test_computed_feature_flag_key_fails_on_the_native_table(self) -> None:
        _create_event(
            team=self.team,
            distinct_id="computed-flag-key",
            event="computed-flag-key",
            properties={"$feature/checkout": "control", "$active_feature_flags": ["checkout"]},
        )
        flush_persons_and_events()
        query = (
            "SELECT JSONExtractString(properties, concat('$feature/', 'checkout')) "
            "FROM events WHERE event = 'computed-flag-key'"
        )

        legacy = execute_hogql_query(
            query,
            team=self.team,
            context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=False),
        )
        assert legacy.results == [("control",)]

        with pytest.raises(ExposedCHQueryError, match="can't be read through a key computed per row"):
            execute_hogql_query(
                query,
                team=self.team,
                context=HogQLContext(team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=True),
            )

    @parameterized.expand(
        [
            (
                "runtime_json_keys",
                _RUNTIME_JSON_KEY_SELECT,
                None,
                None,
                [
                    ("1", 1, "String", '"s1"', ["1", "s1"], "user@example.com", "user@example.com", 1, 1),
                    ("s2", 1, "String", '"s2"', ["3", "s2"], "", "", 0, 0),
                    ("", 0, "Null", "", ["", ""], "", "", 0, 0),
                ],
            ),
            (
                "runtime_json_keys_restricted",
                _RUNTIME_JSON_KEY_SELECT,
                "secret",
                None,
                [
                    ("1", 1, "String", "", ["1", ""], "user@example.com", "user@example.com", 1, 1),
                    ("", 0, "Null", "", ["3", ""], "", "", 0, 0),
                    ("", 0, "Null", "", ["", ""], "", "", 0, 0),
                ],
            ),
            (
                "runtime_json_keys_restricted_moved",
                _RUNTIME_JSON_KEY_SELECT,
                "$set",
                None,
                [
                    ("1", 1, "String", '"s1"', ["1", "s1"], "", "", 0, 0),
                    ("s2", 1, "String", '"s2"', ["3", "s2"], "", "", 0, 0),
                    ("", 0, "Null", "", ["", ""], "", "", 0, 0),
                ],
            ),
            (
                "computed_key_below_a_named_key",
                "SELECT JSONExtractString(properties, '$set', concat('em', 'ail'))",
                None,
                None,
                [("user@example.com",), ("",), ("",)],
            ),
            (
                "computed_key_below_a_restricted_named_key",
                "SELECT JSONExtractString(properties, '$set', concat('em', 'ail'))",
                "$set",
                None,
                [("",), ("",), ("",)],
            ),
            (
                "moved_key_read_as_a_deeper_key",
                "SELECT JSONExtractString(properties, 'by_tier', JSONExtractString(properties, '$set_once', 'tier'))",
                None,
                None,
                [("ok",), ("",), ("",)],
            ),
            (
                "array_index_over_mixed_types",
                "SELECT properties.arr.1, properties.arr[1], properties.nested_arr.1.2, properties.arr_obj.1.id, "
                "toFloat(properties.nested_arr.1.2)",
                None,
                None,
                [("x", "x", "2", "1", 2.0), (None, None, None, None, None), (None, None, None, None, None)],
            ),
            (
                "array_index_on_an_exception_list",
                "SELECT properties.$exception_functions[-1], properties.$exception_functions.1",
                None,
                None,
                [("second", "first"), (None, None), (None, None)],
            ),
            (
                "percent_in_key",
                "SELECT JSONExtractString(properties, 'completion%'), JSONHas(properties, 'completion%'), "
                "JSONExtractRaw(properties, 'completion%'), JSONExtractInt(properties, 'completion%')",
                None,
                None,
                [("50", 1, '"50"', 50), ("", 0, "", 0), ("", 0, "", 0)],
            ),
            (
                "materialized_group_property",
                "SELECT goe_0.properties.name, goe_0.properties.name = 'Org One'",
                None,
                "name",
                [("Org One", 1), (None, 0), (None, 0)],
            ),
        ]
    )
    def test_query_shapes_read_the_same_on_both_schemas(
        self,
        _name: str,
        select: str,
        restricted_property: str | None,
        materialized_group_property: str | None,
        expected: list[tuple[Any, ...]],
    ) -> None:
        for minute, properties, group0_properties in (
            (
                30,
                {
                    "k": "a",
                    "a": "1",
                    "secret": "s1",
                    "arr": ["x", "y"],
                    "nested_arr": [[1, 2], [3]],
                    "arr_obj": [{"id": 1}],
                    "completion%": "50",
                    "by_tier": {"gold": "ok"},
                    "$exception_functions": ["first", "second"],
                    "$set": {"email": "user@example.com"},
                    "$set_once": {"tier": "gold"},
                },
                {"name": "Org One"},
            ),
            (31, {"k": "secret", "a": "3", "secret": "s2", "arr": "notarr", "nested_arr": 7, "arr_obj": "o"}, None),
            (32, {"k": "missing", "arr": 5}, None),
        ):
            _create_event(
                team=self.team,
                distinct_id="shape-parity",
                event="shape-parity",
                timestamp=f"2024-01-15T10:{minute}:00Z",
                properties=properties,
                group0_properties=group0_properties,
            )
        flush_persons_and_events()
        if materialized_group_property is not None:
            columns = pytest.importorskip("ee.clickhouse.materialized_columns.columns")
            columns.materialize(
                "events", materialized_group_property, table_column=cast(TableColumn, "group0_properties")
            )
            self.addCleanup(cleanup_materialized_columns)

        for use_new_events_schema in (False, True):
            context = HogQLContext(
                team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=use_new_events_schema
            )
            if restricted_property is not None:
                context.restricted_properties = {
                    RestrictedProperty(name=restricted_property, property_type=PropertyDefinition.Type.EVENT)
                }
            response = execute_hogql_query(
                f"{select} FROM events WHERE event = 'shape-parity' ORDER BY timestamp",
                team=self.team,
                context=context,
            )
            assert response.results == expected, use_new_events_schema


# ── Timezone index pruning tests ──────────────────────────────────────────────
#
# The events table uses:
#     PARTITION BY toYYYYMM(timestamp)
#     ORDER BY (team_id, toDate(timestamp), event, ...)
#
# HogQL wraps timestamp fields with toTimeZone(timestamp, tz) for timezone
# support (see PropertySwapper.visit_field). ClickHouse can't derive partition
# or primary key bounds from toTimeZone() comparisons. Since toTimeZone only
# changes display metadata (not the underlying epoch), we move the timezone
# from the field side to the constant side in top-level WHERE range
# comparisons, letting the planner see bare timestamp for pruning.


def _get_index_by_type(indexes: list[dict], type_name: str) -> dict | None:
    for idx in indexes:
        if idx.get("Type") == type_name:
            return idx
    return None


class TestTimezoneIndexPruning(ClickhouseTestMixin, BaseTest):
    """
    Verify that timezone-aware date filters allow ClickHouse to prune
    partitions and use primary key indexes on the events table.
    """

    def setUp(self):
        super().setUp()
        # Create events across multiple months so ClickHouse produces
        # meaningful EXPLAIN output (otherwise it optimizes to NullSource)
        for month in range(1, 7):
            for day_offset in range(5):
                _create_event(
                    team=self.team,
                    distinct_id=f"user_{day_offset}",
                    event="$pageview",
                    timestamp=datetime(2024, month, 10 + day_offset),
                )
        flush_persons_and_events()

    def _events_table_ref(self) -> str:
        return "events_json" if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else "events"

    def _assert_primary_key_uses_timestamp_range(self, primary_key: dict) -> None:
        pk_keys = primary_key.get("Keys", [])
        expected_timestamp_key = "toDate(timestamp)"
        assert any(expected_timestamp_key in key for key in pk_keys), (
            f"Expected PK to use {expected_timestamp_key}, got Keys={pk_keys}"
        )

    def _compile_hogql(self, hogql: str, timezone: str = "UTC") -> tuple[str, dict[str, object]]:
        self.team.timezone = timezone
        self.team.save()
        # This class asserts the structural shape of toTimeZone stripping (a PropertySwapper concern).
        # Predicate pushdown is orthogonal: it relocates the (already-stripped) WHERE into an events subquery,
        # changing where these comparisons appear without changing the tz behavior. Disable it here so the
        # assertions stay about tz stripping; pushdown has its own test suite.
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(pushDownPredicates=False),
        )
        node = parse_select(hogql)
        clickhouse_sql, _ = prepare_and_print_ast(node, context=context, dialect="clickhouse")
        return clickhouse_sql, context.values

    def test_bare_timestamp_prunes_partition_and_primary_key(self):
        """Bare timestamp comparisons allow partition and primary key pruning."""
        sql = (
            f"SELECT count() FROM {self._events_table_ref()} "
            f"WHERE team_id = {self.team.pk} "
            f"AND timestamp >= '2024-03-01' AND timestamp < '2024-04-01'"
        )
        indexes = get_indexes_from_explain(sql)

        pruning_index = _get_index_by_type(indexes, "Min-Max")
        assert pruning_index is not None
        assert pruning_index["Condition"] != "true"
        assert pruning_index["Selected Parts"] < pruning_index["Initial Parts"], pruning_index

        primary_key = _get_index_by_type(indexes, "PrimaryKey")
        assert primary_key is not None
        self._assert_primary_key_uses_timestamp_range(primary_key)
        assert primary_key.get("Condition") != "true"

    @parameterized.expand(["UTC", "America/New_York"])
    def test_toTimeZone_breaks_partition_and_pk_pruning(self, tz):
        """toTimeZone(timestamp, tz) breaks partition pruning and PK date usage.

        If this test starts failing, ClickHouse has learned to derive
        toYYYYMM(timestamp) / toDate(timestamp) bounds from toTimeZone()
        comparisons, and we can remove the toTimeZone-stripping workaround
        entirely (PropertySwapper.visit_compare_operation).
        """
        sql = (
            f"SELECT count() FROM {self._events_table_ref()} "
            f"WHERE team_id = {self.team.pk} "
            f"AND toTimeZone(timestamp, '{tz}') >= '2024-03-01' "
            f"AND toTimeZone(timestamp, '{tz}') < '2024-04-01'"
        )
        indexes = get_indexes_from_explain(sql)

        partition = _get_index_by_type(indexes, "Partition")
        assert partition is not None
        assert partition.get("Condition") == "true", (
            f"tz={tz}: ClickHouse is now pruning partitions with toTimeZone — "
            f"the workaround may be removable. "
            f"Partition Condition={partition.get('Condition')!r}"
        )

    @parameterized.expand(
        [
            ("infix_and", "timestamp >= '2024-03-01' AND timestamp < '2024-04-01'"),
            ("date_bounds", "timestamp >= toDate('2024-03-01') AND timestamp < toDate('2024-04-01')"),
        ]
    )
    def test_hogql_compiled_query_has_partition_pruning(self, _name, where):
        """The HogQL pipeline strips toTimeZone from WHERE comparisons to restore pruning."""
        sql, values = self._compile_hogql(f"SELECT count() FROM events WHERE {where}", timezone="America/New_York")
        indexes = get_indexes_from_explain(sql, values)

        pruning_index = _get_index_by_type(indexes, "Min-Max")
        assert pruning_index is not None
        assert pruning_index["Condition"] != "true"
        assert pruning_index["Selected Parts"] < pruning_index["Initial Parts"], pruning_index

        primary_key = _get_index_by_type(indexes, "PrimaryKey")
        assert primary_key is not None
        self._assert_primary_key_uses_timestamp_range(primary_key)

    def test_toTimeZone_stripped_from_where_but_kept_in_select(self):
        """toTimeZone should be stripped from top-level WHERE range comparisons
        but preserved in SELECT expressions and inside function calls."""
        sql, _ = self._compile_hogql(
            "SELECT timestamp FROM events WHERE timestamp >= '2024-03-01' AND timestamp < '2024-04-01'",
            timezone="America/New_York",
        )
        where_clause = sql.split("WHERE")[1]
        select_clause = sql.split("WHERE")[0]
        assert "toTimeZone" not in where_clause, f"Expected toTimeZone stripped from WHERE, got:\n{where_clause}"
        assert "toTimeZone" in select_clause, f"Expected toTimeZone in SELECT for display, got:\n{select_clause}"

    @parameterized.expand(
        [
            ("assume_not_null_date_bound", "assumeNotNull(toStartOfWeek(toDateTime('2024-03-03 00:00:00')))"),
            ("computed_non_null_bound", "plus(assumeNotNull(toDateTime('2024-03-03 00:00:00')), toIntervalSecond(0))"),
        ]
    )
    def test_anchored_non_null_bound_keeps_comparison_unwrapped(self, _name, bound):
        sql, _ = self._compile_hogql(
            f"SELECT count() FROM posthog.hog_invocation_results WHERE scheduled_at >= {bound}",
            timezone="America/New_York",
        )
        assert re.search(r"greaterOrEquals\([\w.]*scheduled_at, ", sql), sql
        assert not re.search(r"ifNull\(greaterOrEquals\([\w.]*scheduled_at", sql), sql

    def test_toTimeZone_not_stripped_inside_function_calls(self):
        """toTimeZone should NOT be stripped from comparisons inside function calls."""
        sql, _ = self._compile_hogql(
            "SELECT if(timestamp >= '2024-03-01', 'yes', 'no') FROM events",
            timezone="America/New_York",
        )
        assert "toTimeZone" in sql, f"Expected toTimeZone preserved inside if(), got:\n{sql}"

        # Mix: WHERE comparison (stripped) + nested in if() in SELECT (preserved)
        sql, _ = self._compile_hogql(
            "SELECT if(timestamp >= '2024-01-01', 'new', 'old') FROM events "
            "WHERE timestamp >= '2024-03-01' AND timestamp < '2024-04-01'",
            timezone="America/New_York",
        )
        where_clause = sql.split("WHERE")[1]
        select_clause = sql.split("WHERE")[0]
        assert "toTimeZone" not in where_clause, f"Expected toTimeZone stripped from WHERE, got:\n{where_clause}"
        assert "toTimeZone" in select_clause, f"Expected toTimeZone preserved in SELECT if(), got:\n{select_clause}"

    def test_subquery_in_where_does_not_inherit_stripping(self):
        """A subquery's SELECT inside a WHERE should NOT inherit stripping from the outer WHERE."""
        sql, _ = self._compile_hogql(
            "SELECT count() FROM events "
            "WHERE timestamp >= (SELECT min(timestamp) FROM events WHERE timestamp >= '2024-01-01')",
            timezone="America/New_York",
        )
        # The outer WHERE >= should strip toTimeZone from events.timestamp
        assert re.search(r"greaterOrEquals\(events\.timestamp,", sql), (
            f"Expected bare events.timestamp in outer WHERE, got:\n{sql}"
        )
        # The inner subquery's SELECT min(timestamp) should still have toTimeZone
        assert re.search(r"min\(toTimeZone\(", sql), f"Expected toTimeZone preserved in subquery SELECT, got:\n{sql}"
        # The inner WHERE should also strip toTimeZone
        assert re.search(r"greaterOrEquals\(events\.timestamp, toDateTime64", sql), (
            f"Expected bare events.timestamp in inner WHERE too, got:\n{sql}"
        )

    def test_toTimeZone_preserved_in_having(self):
        """HAVING should preserve toTimeZone — only WHERE/PREWHERE benefits from pruning."""
        sql, _ = self._compile_hogql(
            "SELECT event, max(timestamp) as max_ts FROM events "
            "WHERE timestamp >= '2024-03-01' AND timestamp < '2024-04-01' "
            "GROUP BY event HAVING max(timestamp) >= '2024-03-15'",
            timezone="America/New_York",
        )
        # The HAVING max(timestamp) comparison should preserve toTimeZone
        assert re.search(r"HAVING.*toTimeZone", sql), f"Expected toTimeZone preserved in HAVING, got:\n{sql}"

    def _assert_correct_results(self, hogql: str, timezone: str, expected_count: int):
        self.team.timezone = timezone
        self.team.save()
        response = execute_hogql_query(hogql, team=self.team)
        assert response.results is not None
        assert response.results[0][0] == expected_count, (
            f"tz={timezone}: expected {expected_count}, got {response.results[0][0]}"
        )

    def test_dst_boundary_does_not_drop_events(self):
        """America/New_York DST switch: events near midnight must not be missed."""
        _create_event(
            team=self.team, distinct_id="dst_user", event="dst_test", timestamp=datetime(2024, 3, 10, 5, 30, 0)
        )
        _create_event(
            team=self.team, distinct_id="dst_user", event="dst_test", timestamp=datetime(2024, 3, 10, 6, 30, 0)
        )
        flush_persons_and_events()

        hogql = "SELECT count() FROM events WHERE event = 'dst_test' AND timestamp >= '2024-03-10' AND timestamp < '2024-03-11'"
        self._assert_correct_results(hogql, timezone="America/New_York", expected_count=2)

    @parameterized.expand(
        [
            ("to_date", "timestamp >= toDate('2024-03-01') AND timestamp < toDate('2024-03-02')"),
            (
                "start_of_month",
                "timestamp >= toStartOfMonth(toDateTime('2024-03-15 00:00:00')) AND timestamp < toDate('2024-03-02')",
            ),
        ]
    )
    def test_date_bounds_use_project_timezone(self, _name, where):
        events_table = (
            EVENTS_JSON_DATA_TABLE if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else EVENTS_DATA_TABLE()
        )
        # A row past 2262 overflows any later comparison against a 9-decimal bound, whatever the team.
        self.addCleanup(
            sync_execute,
            f"ALTER TABLE {events_table} DELETE WHERE team_id = {self.team.pk} AND timestamp >= '2262-01-01' SETTINGS mutations_sync = 2",
        )
        for timestamp in (
            datetime(2024, 2, 29, 14, 30, 0),
            datetime(2024, 2, 29, 15, 30, 0),
            datetime(2024, 3, 1, 14, 0, 0),
            datetime(2299, 12, 31, 0, 0, 0),
        ):
            _create_event(team=self.team, distinct_id="tokyo_user", event="tokyo_date_test", timestamp=timestamp)
        flush_persons_and_events()

        hogql = f"SELECT count() FROM events WHERE event = 'tokyo_date_test' AND {where}"
        self._assert_correct_results(hogql, timezone="Asia/Tokyo", expected_count=2)

    def test_nanosecond_bound_keeps_its_precision(self):
        for timestamp in (datetime(2024, 3, 1, 12, 0, 0), datetime(2024, 3, 1, 12, 0, 1)):
            _create_event(team=self.team, distinct_id="nano_user", event="nano_test", timestamp=timestamp)
        flush_persons_and_events()

        hogql = "SELECT count() FROM events WHERE event = 'nano_test' AND timestamp >= toDateTime64('2024-03-01 12:00:00.000000500', 9)"
        self._assert_correct_results(hogql, timezone="UTC", expected_count=1)

    def test_positive_utc_offset_does_not_drop_events(self):
        """Asia/Tokyo (UTC+9): midnight Tokyo = 15:00 UTC the previous day."""
        _create_event(
            team=self.team, distinct_id="tokyo_user", event="tokyo_test", timestamp=datetime(2024, 2, 29, 15, 30, 0)
        )
        _create_event(
            team=self.team, distinct_id="tokyo_user", event="tokyo_test", timestamp=datetime(2024, 3, 1, 14, 0, 0)
        )
        flush_persons_and_events()

        hogql = "SELECT count() FROM events WHERE event = 'tokyo_test' AND timestamp >= '2024-03-01' AND timestamp < '2024-03-02'"
        self._assert_correct_results(hogql, timezone="Asia/Tokyo", expected_count=2)

    def test_utc_returns_correct_results(self):
        _create_event(
            team=self.team, distinct_id="utc_user", event="utc_test", timestamp=datetime(2024, 3, 1, 0, 30, 0)
        )
        _create_event(
            team=self.team, distinct_id="utc_user", event="utc_test", timestamp=datetime(2024, 3, 1, 23, 30, 0)
        )
        flush_persons_and_events()

        hogql = "SELECT count() FROM events WHERE event = 'utc_test' AND timestamp >= '2024-03-01' AND timestamp < '2024-03-02'"
        self._assert_correct_results(hogql, timezone="UTC", expected_count=2)

    def test_brazil_historical_dst_does_not_drop_events(self):
        """Brazil dropped DST in 2019. Events during the old DST period must still work."""
        _create_event(
            team=self.team, distinct_id="brazil_user", event="brazil_test", timestamp=datetime(2018, 11, 15, 2, 30, 0)
        )
        _create_event(
            team=self.team, distinct_id="brazil_user", event="brazil_test", timestamp=datetime(2018, 11, 15, 12, 0, 0)
        )
        flush_persons_and_events()

        hogql = "SELECT count() FROM events WHERE event = 'brazil_test' AND timestamp >= '2018-11-15' AND timestamp < '2018-11-16'"
        self._assert_correct_results(hogql, timezone="America/Sao_Paulo", expected_count=2)

    def test_half_hour_offset_does_not_drop_events(self):
        """Asia/Kolkata (UTC+5:30): midnight Kolkata = 18:30 UTC the previous day."""
        _create_event(
            team=self.team, distinct_id="kolkata_user", event="kolkata_test", timestamp=datetime(2024, 2, 29, 18, 30, 0)
        )
        _create_event(
            team=self.team, distinct_id="kolkata_user", event="kolkata_test", timestamp=datetime(2024, 3, 1, 17, 0, 0)
        )
        flush_persons_and_events()

        hogql = "SELECT count() FROM events WHERE event = 'kolkata_test' AND timestamp >= '2024-03-01' AND timestamp < '2024-03-02'"
        self._assert_correct_results(hogql, timezone="Asia/Kolkata", expected_count=2)

    def test_lord_howe_half_hour_dst_does_not_drop_events(self):
        """Australia/Lord_Howe: 30-minute DST shift (UTC+10:30 → UTC+11)."""
        _create_event(
            team=self.team, distinct_id="lhi_user", event="lhi_test", timestamp=datetime(2024, 1, 15, 13, 0, 0)
        )
        _create_event(
            team=self.team, distinct_id="lhi_user", event="lhi_test", timestamp=datetime(2024, 1, 15, 22, 0, 0)
        )
        flush_persons_and_events()

        hogql = "SELECT count() FROM events WHERE event = 'lhi_test' AND timestamp >= '2024-01-16' AND timestamp < '2024-01-17'"
        self._assert_correct_results(hogql, timezone="Australia/Lord_Howe", expected_count=2)

    @parameterized.expand(["UTC", "America/New_York", "Asia/Tokyo"])
    def test_iso8601_z_suffixed_filter_value_does_not_error(self, tz):
        """ISO 8601 filter values with a trailing `Z` must parse (not hit the strict
        toDateTime64 parser, which throws) and honor the UTC offset regardless of the
        team timezone — so all three timezones select the same three UTC instants."""
        hogql = (
            "SELECT count() FROM events WHERE event = '$pageview' "
            "AND timestamp >= '2024-03-12T00:00:00.000Z' "
            "AND timestamp < '2024-03-15T00:00:00.000Z'"
        )
        self._assert_correct_results(hogql, timezone=tz, expected_count=3)

    def test_constant_gets_timezone_annotation(self):
        """Bare string constants get wrapped with toDateTime64(..., 6, tz)."""
        sql, values = self._compile_hogql(
            "SELECT count() FROM events WHERE timestamp >= '2024-03-01' AND timestamp < '2024-04-01'",
            timezone="America/New_York",
        )
        assert "toDateTime64" in sql, f"Expected toDateTime64 wrapping on constants, got:\n{sql}"
        assert "America/New_York" in values.values(), f"Expected timezone in parameterized values, got:\n{values}"

    def test_alias_preserved_when_recursing_into_assumeNotNull(self):
        """Alias wrappers on assumeNotNull(toDateTime(...)) constants must be preserved."""
        from posthog.hogql import ast as ast_module
        from posthog.hogql.transforms.property_types import PropertySwapper

        inner_call = ast_module.Call(name="toDateTime", args=[ast_module.Constant(value="2024-03-01")])
        assume_call = ast_module.Call(name="assumeNotNull", args=[inner_call])
        aliased = ast_module.Alias(alias="date_from", expr=assume_call)

        result = PropertySwapper._anchor_to_timezone(aliased, "America/New_York")

        assert isinstance(result, ast_module.Alias), f"Expected Alias wrapper preserved, got {type(result).__name__}"
        assert result.alias == "date_from"
        assert isinstance(result.expr, ast_module.Call)
        assert result.expr.name == "assumeNotNull"

    def test_alias_not_added_when_not_present(self):
        """When there's no Alias wrapper, the result should not have one either."""
        from posthog.hogql import ast as ast_module
        from posthog.hogql.transforms.property_types import PropertySwapper

        inner_call = ast_module.Call(name="toDateTime", args=[ast_module.Constant(value="2024-03-01")])
        assume_call = ast_module.Call(name="assumeNotNull", args=[inner_call])

        result = PropertySwapper._anchor_to_timezone(assume_call, "America/New_York")

        assert isinstance(result, ast_module.Call), f"Expected Call, got {type(result).__name__}"
        assert result.name == "assumeNotNull"
