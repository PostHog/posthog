import re
import json
import uuid
import dataclasses
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

import time_machine
from posthog.test.base import (
    BaseTest,
    ClickhouseTestMixin,
    _create_event,
    cleanup_materialized_columns,
    flush_persons_and_events,
)
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings

from parameterized import parameterized

from posthog.schema import (
    DataWarehousePropertyFilter,
    DateRange,
    ElementPropertyFilter,
    EventPropertyFilter,
    GroupPropertyFilter,
    HogQLFilters,
    HogQLPropertyFilter,
    HogQLQueryModifiers,
    HogQLQueryResponse,
    InlineCohortCalculation,
    PersonPropertyFilter,
    PersonsOnEventsMode,
    PropertyGroupsMode,
    PropertyOperator,
    SessionPropertyFilter,
)

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.lazy_join_registry import RESOLVERS
from posthog.hogql.database.lazy_join_tags import DATA_WAREHOUSE
from posthog.hogql.database.models import LazyJoin
from posthog.hogql.database.schema.flag_evaluations import join_persons_to_flag_evaluations
from posthog.hogql.database.schema.util.where_clause_extractor import SESSION_BUFFER_DAYS
from posthog.hogql.database.warehouse_join_resolvers import data_warehouse_resolver_params, resolve_data_warehouse_join
from posthog.hogql.errors import QueryError
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_select
from posthog.hogql.printer.utils import prepare_and_print_ast
from posthog.hogql.property import property_to_expr
from posthog.hogql.property_metadata import load_property_metadata
from posthog.hogql.query import HogQLQueryExecutor, execute_hogql_query
from posthog.hogql.transforms.flag_calls_from_flag_evaluations import swap_flag_calls
from posthog.hogql.utils import is_json_verbatim
from posthog.hogql.visitor import clear_locations, clone_expr

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.property_groups import (
    PropertyGroupManager,
    flag_evaluations_property_group_definitions,
    without_materialization,
)
from posthog.constants import AvailableFeature
from posthog.hogql_queries.events_query_runner import SELECT_STAR_FROM_EVENTS_FIELDS
from posthog.models import Team
from posthog.models.group.util import create_group
from posthog.models.instance_setting import override_instance_config
from posthog.models.property import TableColumn
from posthog.models.utils import uuid7
from posthog.session_recordings.queries.test.session_replay_sql import produce_replay_summary
from posthog.test.persons import add_distinct_id, create_group_type_mapping, create_person

from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.property_access_control import PropertyAccessLevel
from products.actions.backend.facade.testing import create_action
from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.util import insert_static_cohort
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_tools.backend.facade.models import DataWarehouseJoin
from products.data_tools.backend.models.expression import DataWarehouseExpression
from products.event_definitions.backend.models import PropertyDefinition
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig
from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable

from ee.clickhouse.materialized_columns.columns import materialize

EVENT_PROBE = "from-event-properties"

# The sessions tables join only on a UUIDv7 session id.
SESSION_ID = str(uuid7())

PAGEVIEWS = "FROM events WHERE event = '$pageview'"
MATERIALIZED_VIEW_COLUMNS = dict.fromkeys(
    ("distinct_id", "name", "wanted", "label", "is_call", "kept", "lower(event)"), "String"
)
NAMES_FROM_BOTH_TABLES = (
    "(SELECT '$feature_flag_called' AS name FROM posthog.flag_evaluations UNION ALL SELECT event AS name FROM events)"
)
COMPILED_QUERY_CHECK = "posthog.hogql.transforms.flag_calls_in_compiled_query"
EVENT_ROWS_FLAG_CALLS = "SELECT count() FROM event_rows WHERE event = '$feature_flag_called'"
KEPT_EXCLUSION = "(SELECT distinct_id, event != '$feature_flag_called' AS kept FROM events)"

FLAG_CALL_CONJUNCTS = (
    "event = '$feature_flag_called' AND properties.$feature_flag = 'probe-flag' AND timestamp >= now() - INTERVAL 7 DAY"
)
FLAG_CALLS_ON_EVENTS = f"SELECT count() FROM events WHERE {FLAG_CALL_CONJUNCTS}"
PAGEVIEW_CONJUNCTS = "event = '$pageview' AND timestamp >= now() - INTERVAL 7 DAY"
PROBE_DISTINCT_IDS = "(SELECT 'probe-distinct-id' AS id) AS d"
FLAG_CALLS_AFTER_A_JOIN = (
    f"SELECT count() FROM {PROBE_DISTINCT_IDS} JOIN events AS e ON e.distinct_id = d.id "
    "WHERE e.event = '$feature_flag_called' AND e.properties.$feature_flag = 'probe-flag' "
    "AND e.timestamp >= now() - INTERVAL 7 DAY"
)


def _create_flag_calls_expression(team: Team) -> str:
    DataWarehouseExpression.objects.for_team(team.pk).create(
        team=team, table_name="events", field_name="flag_calls", expression=f"({FLAG_CALLS_AFTER_A_JOIN})"
    )
    # The transform runs only when the query text names $feature_flag_called. The expression body is not part of that
    # text. Without this filter, the transform skips the query. The test would then pass even if record_added stopped
    # working.
    return "SELECT flag_calls FROM events WHERE event != '$feature_flag_called' AND timestamp >= now() - INTERVAL 7 DAY"


def _create_flag_calls_cohort(team: Team) -> str:
    performed_flag_call = {
        "key": "$feature_flag_called",
        "type": "behavioral",
        "value": "performed_event",
        "negation": False,
        "event_type": "events",
        "time_value": 30,
        "time_interval": "day",
    }
    cohort = Cohort.objects.create(
        team=team, filters={"properties": {"type": "OR", "values": [{"type": "AND", "values": [performed_flag_call]}]}}
    )
    return (
        "SELECT count() FROM events WHERE event IN ('$feature_flag_called', '$pageview') "
        f"AND person_id IN COHORT {cohort.pk} AND timestamp >= now() - INTERVAL 7 DAY"
    )


def _feature_flags_map_read_by_subscript():
    # The `map[key]` read that the `key_<key>` subcolumn replaces. Both reads must return the same values.
    groups = without_materialization(flag_evaluations_property_group_definitions)
    feature_flags = dataclasses.replace(groups["properties"]["feature_flags"], reads_key_subcolumn=False)
    return patch(
        "posthog.hogql.transforms.clickhouse_property_resolution.property_groups",
        PropertyGroupManager(
            {"flag_evaluations": {**groups, "properties": {**groups["properties"], "feature_flags": feature_flags}}}
        ),
    )


def _key_scans(sql: str) -> tuple[int, int, int]:
    # Each of these reads every key of every row. The subcolumn read must add none of them.
    return sql.count("has("), sql.count("mapContains("), sql.count("properties_group_feature_flags.keys")


def _assert_reads_key_subcolumn(subcolumn_sql: str, subscript_sql: str, subcolumn: str) -> None:
    assert subcolumn in subcolumn_sql, subcolumn_sql
    assert "properties_group_feature_flags[" not in subcolumn_sql, subcolumn_sql
    assert "properties_group_feature_flags[" in subscript_sql, subscript_sql
    assert _key_scans(subcolumn_sql) == _key_scans(subscript_sql), subcolumn_sql


# Compares greater than 9 as a number and less than it as a string, so the assertion tells the two
# apart rather than passing under either.
NUMERIC_PROBE = 10


# The filter types an events list or a team's test account filters can hold, with the rows each matches.
FILTER_CASES = [
    ("event", EventPropertyFilter(key="probe", value=EVENT_PROBE, operator=PropertyOperator.EXACT), 1),
    (
        "person",
        PersonPropertyFilter(key="email", value="probe@example.com", operator=PropertyOperator.EXACT),
        1,
    ),
    # The stored person properties carry no referrer or UTM values. The channel type is then "Unknown".
    (
        "person_virtual_property",
        PersonPropertyFilter(key="$virt_initial_channel_type", value="Unknown", operator=PropertyOperator.EXACT),
        1,
    ),
    (
        "group",
        GroupPropertyFilter(key="industry", value="software", operator=PropertyOperator.EXACT, group_type_index=0),
        1,
    ),
    (
        "session",
        SessionPropertyFilter(
            key="$entry_current_url", value="https://example.com/pricing", operator=PropertyOperator.EXACT
        ),
        1,
    ),
    ("element_href", ElementPropertyFilter(key="href", value="/buy", operator=PropertyOperator.EXACT), 0),
    ("element_text", ElementPropertyFilter(key="text", value="Buy", operator=PropertyOperator.EXACT), 0),
    (
        "element_tag_name",
        ElementPropertyFilter(key="tag_name", value="button", operator=PropertyOperator.EXACT),
        0,
    ),
    (
        "element_selector",
        ElementPropertyFilter(key="selector", value="button#buy", operator=PropertyOperator.EXACT),
        0,
    ),
    # A HogQL test account filter can read a traffic virtual property. The row stores no user agent. A row with no
    # user agent classifies as a bot.
    ("hogql_virtual_property", HogQLPropertyFilter(key="properties.$virt_is_bot"), 1),
]


LAZY_JOINS_TO_EVENTS = [
    ("replay", "session_replay_events", "events"),
    ("warehouse", "persons", "calls"),
]
EXPERIMENTS_JOIN = "persons.exposures"
# The experiments resolver copies a bound on its timestamp key into its subquery only from an AND of comparisons.
CREATED_AT_BOUNDS = "created_at >= toDateTime('2000-01-01') AND created_at <= toDateTime('2100-01-01')"


def _lazy_join_cases(shapes: list[tuple[str, str]]) -> list[tuple]:
    return _with_union(
        [
            (f"{shape}_{join}", template.format(j=field, source=source), f"{source}.{field}")
            for shape, template in shapes
            for join, source, field in LAZY_JOINS_TO_EVENTS
        ]
    )


def _with_union(cases: list[tuple]) -> list[tuple]:
    return [
        (f"{name}_{'union' if union else 'no_union'}", *rest, union) for name, *rest in cases for union in (False, True)
    ]


def _join_refusal(join_name: str, reason: str | None = None) -> str:
    """A pattern for the refusal of `join_name`. Without `reason`, the reason is a comparison with flag calls that the
    join can't take."""
    if reason is None:
        reason = re.escape(f"it compares {join_name}.event with $feature_flag_called")
    return re.escape(f"the join {join_name} in this query can't read them there because ") + reason


CURRENT_EMAIL = "current@example.com"
STORED_EMAIL = "probe@example.com"


class TestFlagEvaluationsTable(ClickhouseTestMixin, BaseTest):
    def setUp(self):
        super().setUp()
        self.row_uuid = uuid.uuid4()
        self.person_id = uuid.uuid4()
        self.occurred_at = datetime.now(UTC) - timedelta(minutes=5)
        self._insert_row(
            self.row_uuid,
            {
                "$feature_flag": "probe-flag",
                "$feature_flag_response": "variant-x",
                "$session_id": SESSION_ID,
                "$feature_flag_request_id": "req-456",
                "$group_0": "acme",
                "$window_id": "probe-window",
                "probe": EVENT_PROBE,
                "count": NUMERIC_PROBE,
            },
        )

    def _insert_row(
        self,
        row_uuid: uuid.UUID,
        properties: dict[str, str | int | None],
        person_properties: dict[str, str | int] | None = None,
    ) -> None:
        # The nine typed columns are DEFAULT-computed from `properties` on the sharded table, so a
        # producer cannot write them and this insert must not name them.
        sync_execute(
            """
            INSERT INTO writable_flag_evaluations
                (uuid, event, properties, timestamp, team_id, distinct_id, created_at, person_id, person_properties)
            VALUES
            """,
            [
                (
                    str(row_uuid),
                    "$feature_flag_called",
                    json.dumps(properties),
                    self.occurred_at,
                    self.team.pk,
                    "probe-distinct-id",
                    self.occurred_at,
                    str(self.person_id),
                    json.dumps(
                        person_properties
                        if person_properties is not None
                        else {"email": "probe@example.com", "plan": "free", "age": NUMERIC_PROBE}
                    ),
                )
            ],
        )

    def _execute(
        self,
        columns: str,
        where: str = "",
        modifiers: HogQLQueryModifiers | None = None,
        source: str = "posthog.flag_evaluations",
        *,
        row_uuids: tuple[uuid.UUID, ...] = (),
        placeholders: dict[str, ast.Expr] | None = None,
    ):
        uuids = ", ".join(f"'{row_uuid}'" for row_uuid in row_uuids or (self.row_uuid,))
        # settings.DEBUG is False under the test runner, so the org gate fail-closes and prunes the
        # table. test_database.py covers the gate itself; here it only has to be out of the way.
        context = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True)
        with patch(
            "products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled",
            return_value=True,
        ):
            return execute_hogql_query(
                f"SELECT {columns} FROM {source} WHERE uuid IN ({uuids}){where}",
                team=self.team,
                placeholders=placeholders,
                context=context,
                modifiers=modifiers,
                pretty=False,
            )

    def _select(
        self,
        columns: str,
        where: str = "",
        *,
        row_uuids: tuple[uuid.UUID, ...] = (),
        placeholders: dict[str, ast.Expr] | None = None,
    ):
        return self._execute(columns, where, row_uuids=row_uuids, placeholders=placeholders).results

    def _print_and_run(self, query: ast.SelectQuery | ast.SelectSetQuery) -> tuple[str, list]:
        # HogQL refuses a `%` in an identifier, and execute_hogql_query also prints the HogQL text. This prints only the
        # ClickHouse SQL.
        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            enable_select_queries=True,
            modifiers=create_default_modifiers_for_team(
                self.team, HogQLQueryModifiers(propertyGroupsMode=PropertyGroupsMode.OPTIMIZED)
            ),
        )
        with patch(
            "products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled",
            return_value=True,
        ):
            sql, _ = prepare_and_print_ast(clone_expr(query), context, "clickhouse")
        return sql, sync_execute(sql, context.values)

    def _query_events(
        self,
        query: str | ast.SelectQuery | ast.SelectSetQuery,
        *,
        rewrite: bool = True,
        filters: HogQLFilters | None = None,
        modifiers: HogQLQueryModifiers | None = None,
        mode: FlagEvaluationsMode = FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
        union: bool | None = None,
        database: Callable[[], Database] | None = None,
    ) -> HogQLQueryResponse:
        # The force-events switch does not move FLAG_EVALUATIONS_ONLY. The events-side baseline therefore runs on mode 1.
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization,
            defaults={"flag_evaluations_mode": mode if rewrite else FlagEvaluationsMode.READ_FLAG_EVALUATIONS},
        )
        # The native JSON events table moves flag-call reads to flag_evaluations whatever the mode, so the baseline also
        # turns the rewrite off.
        baseline = (
            {}
            if rewrite
            else {"context": HogQLContext(team_id=self.team.pk, rewrite_flag_calls_to_flag_evaluations=False)}
        )
        with ExitStack() as stack:
            stack.enter_context(override_instance_config("FLAG_EVALUATIONS_READS_FORCE_EVENTS", not rewrite))
            if union is not None:
                enabled = {"hogql-flag-calls-union"} if union else set()
                stack.enter_context(
                    patch(
                        "posthog.hogql.database.database.feature_enabled_or_false",
                        side_effect=lambda key, *args, **kwargs: key in enabled,
                    )
                )
            # Database.create_for reads the mode and the union flag, so the database is built after both are set.
            if database is not None:
                baseline = {
                    "context": HogQLContext(
                        team_id=self.team.pk, team=self.team, database=database(), enable_select_queries=True
                    )
                }
            return execute_hogql_query(
                query, team=self.team, filters=filters, modifiers=modifiers, pretty=False, **baseline
            )

    def _override(self, person_id: uuid.UUID, version: int, is_deleted: bool = False) -> None:
        sync_execute(
            "INSERT INTO person_distinct_id_overrides (team_id, distinct_id, person_id, version, is_deleted) VALUES",
            [(self.team.pk, "probe-distinct-id", str(person_id), version, int(is_deleted))],
        )

    def _restrict(self, name: str, property_type, group_type_index: int | None = None) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        definition = PropertyDefinition.objects.create(
            team=self.team,
            name=name,
            property_type="String",
            type=property_type,
            group_type_index=group_type_index,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=definition,
            access_level=PropertyAccessLevel.NONE.value,
        )

    def test_every_field_reads_its_own_physical_column(self):
        results = self._select(
            "flag_key, response, session_id, request_id, `$group_0`, goe_0.key, `$window_id`, person_id, person.id, "
            "person_mode, properties.probe"
        )

        assert results == [
            (
                "probe-flag",
                "variant-x",
                SESSION_ID,
                "req-456",
                "acme",
                "acme",
                "probe-window",
                self.person_id,
                self.person_id,
                "full",
                EVENT_PROBE,
            )
        ]

    def test_shards_compute_the_property_group_maps_on_insert(self):
        row_uuid = uuid.uuid4()
        sync_execute(
            """
            INSERT INTO writable_flag_evaluations
                (uuid, event, properties, person_properties, timestamp, team_id, distinct_id)
            VALUES
            """,
            [
                (
                    str(row_uuid),
                    "$feature_flag_called",
                    json.dumps(
                        {
                            "quote": 'a"b',
                            "nulled": None,
                            "$lib": "web",
                            "token": "t",
                            "keep": "yes",
                            "$feature_flag": "beta",
                            "$feature_flag_response": "true",
                            "$feature/beta": True,
                            "$feature/variant": 'a"b',
                            "$feature/nulled": None,
                        }
                    ),
                    json.dumps({"email": "a@example.com", "$creator_event_uuid": "x"}),
                    self.occurred_at,
                    self.team.pk,
                    "probe-distinct-id",
                )
            ],
        )

        rows = sync_execute(
            "SELECT properties_group_custom, properties_group_feature_flags, person_properties_map_custom "
            "FROM flag_evaluations WHERE uuid = %(uuid)s",
            {"uuid": str(row_uuid)},
        )

        assert rows == [
            (
                {"quote": 'a"b', "keep": "yes"},
                {"$feature/beta": "true", "$feature/variant": 'a"b'},
                {"email": "a@example.com"},
            )
        ]

    def test_custom_property_filter_reads_the_property_group_map_for_an_ordinary_value(self):
        where = f" AND properties.probe = '{EVENT_PROBE}'"
        json_read = self._execute(
            "properties.probe", where, modifiers=HogQLQueryModifiers(propertyGroupsMode=PropertyGroupsMode.DISABLED)
        )
        map_read = self._execute(
            "properties.probe", where, modifiers=HogQLQueryModifiers(propertyGroupsMode=PropertyGroupsMode.OPTIMIZED)
        )

        # A read that falls back to the JSON returns the same rows. Only the printed SQL shows whether the
        # filter reads the map. Only a map read can use the bloom filter indexes.
        assert "equals(flag_evaluations.properties_group_custom[" in (map_read.clickhouse or "")
        assert "properties_group_custom" not in (json_read.clickhouse or "")
        assert map_read.results == json_read.results == [(EVENT_PROBE,)]

    @parameterized.expand(
        [
            ("equals", "properties.`$feature/beta` = 'true'", 1),
            ("not_equals", "properties.`$feature/beta` != 'true'", 4),
            ("in", "properties.`$feature/variant` IN ('control', 'test')", 2),
            ("like", "properties.`$feature/variant` LIKE 'cont%'", 1),
            ("missing_key", "properties.`$feature/absent` = 'true'", 0),
            ("empty_string", "properties.`$feature/beta` = ''", 1),
            ("is_null", "properties.`$feature/beta` IS NULL", 2),
            ("is_not_null", "properties.`$feature/beta` IS NOT NULL", 3),
            ("boolean_true", "properties.`$feature/beta` = true", 1, True),
            ("boolean_false", "properties.`$feature/beta` = false", 1, True),
        ]
    )
    def test_feature_flag_property_filter_returns_the_same_rows_from_the_subcolumn_the_map_and_the_json(
        self, _name: str, predicate: str, matches: int, boolean_definition: bool = False
    ):
        if boolean_definition:
            PropertyDefinition.objects.create(
                team=self.team, name="$feature/beta", property_type="Boolean", type=PropertyDefinition.Type.EVENT
            )
        rows: dict[uuid.UUID, dict[str, str | int | None]] = {
            uuid.uuid4(): {"$feature/beta": True, "$feature/variant": "control"},
            uuid.uuid4(): {"$feature/beta": False, "$feature/variant": "test"},
            uuid.uuid4(): {"$feature/beta": None, "$feature/variant": "other"},
            uuid.uuid4(): {"$feature/beta": "", "$feature/variant": ""},
            uuid.uuid4(): {},
        }
        for row_uuid, properties in rows.items():
            self._insert_row(row_uuid, properties)
        columns = "uuid, properties.`$feature/beta`, properties.`$feature/variant`"
        where = f" AND {predicate} ORDER BY uuid"
        optimized = HogQLQueryModifiers(propertyGroupsMode=PropertyGroupsMode.OPTIMIZED)

        json_read = self._execute(
            columns,
            where,
            modifiers=HogQLQueryModifiers(propertyGroupsMode=PropertyGroupsMode.DISABLED),
            row_uuids=tuple(rows),
        )
        subcolumn_read = self._execute(columns, where, modifiers=optimized, row_uuids=tuple(rows))
        with _feature_flags_map_read_by_subscript():
            subscript_read = self._execute(columns, where, modifiers=optimized, row_uuids=tuple(rows))

        _assert_reads_key_subcolumn(
            subcolumn_read.clickhouse or "",
            subscript_read.clickhouse or "",
            "properties_group_feature_flags.`key_$feature/beta`",
        )
        assert len(json_read.results) == matches
        assert subcolumn_read.results == subscript_read.results == json_read.results

    @parameterized.expand(
        [
            ("dash", "$feature/a-b"),
            ("dot", "$feature/a.b"),
            ("backtick", "$feature/a`b"),
            ("single_quote", "$feature/a'b"),
            ("backslash", "$feature/a\\b"),
            ("percent", "$feature/a%b"),
            ("space", "$feature/a b"),
        ]
    )
    def test_feature_flag_with_a_key_that_needs_escaping_reads_the_same_values_from_its_subcolumn_as_from_the_map(
        self, _name: str, key: str
    ):
        stored: dict[uuid.UUID, tuple[str | bool | None, str | None]] = {
            uuid.uuid4(): (True, "true"),
            uuid.uuid4(): (False, "false"),
            uuid.uuid4(): ("control", "control"),
            uuid.uuid4(): ("", ""),
            uuid.uuid4(): (None, None),
        }
        for row_uuid, (value, _) in stored.items():
            self._insert_row(row_uuid, {key: value})
        absent_uuid = uuid.uuid4()
        self._insert_row(absent_uuid, {})
        expected_values = {row_uuid: read for row_uuid, (_, read) in stored.items()} | {absent_uuid: None}
        query = parse_select(
            "SELECT uuid, {flag} AS value, {flag} = 'true', {flag} = 'false', {flag} = 'control', {flag} = '', "
            "{flag} IN ('true', 'control') FROM posthog.flag_evaluations WHERE uuid IN {uuids} ORDER BY uuid",
            placeholders={
                "flag": ast.Field(chain=["properties", key]),
                "uuids": ast.Tuple(exprs=[ast.Constant(value=str(row_uuid)) for row_uuid in expected_values]),
            },
        )

        subcolumn_sql, subcolumn_rows = self._print_and_run(query)
        with _feature_flags_map_read_by_subscript():
            subscript_sql, subscript_rows = self._print_and_run(query)

        _assert_reads_key_subcolumn(subcolumn_sql, subscript_sql, ".`key_$feature/a")
        assert {row[0]: row[1] for row in subscript_rows} == expected_values
        assert subcolumn_rows == subscript_rows

    @parameterized.expand(
        [
            ("flag", "$feature_flag", "probe-flag", "flag_key"),
            ("response", "$feature_flag_response", "variant-x", "response"),
            ("session", "$session_id", SESSION_ID, "session_id"),
        ]
    )
    def test_property_with_a_typed_column_reads_the_column_not_the_json(
        self, _name: str, property_name: str, value: str, column: str
    ):
        read = self._execute(f"properties.`{property_name}`", f" AND properties.`{property_name}` = '{value}'")

        sql = read.clickhouse or ""
        assert read.results == [(value,)]
        assert "JSONExtractRaw" not in sql
        assert f"equals(flag_evaluations.{column}, " in sql

    def test_property_with_a_typed_column_reads_the_json_when_materialization_is_disabled(self):
        read = self._execute("properties.$feature_flag", modifiers=HogQLQueryModifiers(materializationMode="disabled"))

        assert read.results == [("probe-flag",)]
        assert "JSONExtractRaw(flag_evaluations.properties," in (read.clickhouse or "")

    def test_property_response_reads_null_for_an_empty_string(self):
        row_uuid = uuid.uuid4()
        self._insert_row(row_uuid, {"$feature_flag": "probe-flag", "$feature_flag_response": ""})

        assert self._select("properties.$feature_flag_response", row_uuids=(row_uuid,)) == [(None,)]

    @parameterized.expand(
        [
            ("json_null", {"$feature_flag_response": None}),
            ("missing", {}),
            ("empty_string", {"$feature_flag_response": ""}),
            ("null_string", {"$feature_flag_response": "null"}),
        ]
    )
    def test_null_or_missing_response_reads_and_filters_as_null(
        self, _name: str, response_property: dict[str, str | None]
    ):
        row_uuid = uuid.uuid4()
        self._insert_row(row_uuid, {"$feature_flag": "probe-flag", **response_property})
        is_set, is_not_set = (
            property_to_expr(DataWarehousePropertyFilter(key="response", operator=operator), self.team)
            for operator in (PropertyOperator.IS_SET, PropertyOperator.IS_NOT_SET)
        )

        both_rows = (row_uuid, self.row_uuid)

        assert self._select("response", row_uuids=(row_uuid,)) == [(None,)]
        assert self._select("uuid", " AND {filter}", row_uuids=both_rows, placeholders={"filter": is_not_set}) == [
            (row_uuid,)
        ]
        assert self._select("uuid", " AND {filter}", row_uuids=both_rows, placeholders={"filter": is_set}) == [
            (self.row_uuid,)
        ]
        assert self._select("uuid", " AND response != 'variant-x'", row_uuids=(row_uuid,)) == [(row_uuid,)]

    def test_person_id_follows_a_later_merge(self):
        # Ingestion never rewrites the person on the row, so only the read can correct it. Drop the
        # override join and `uniq(person_id)` counts the pre-merge and the post-merge person as two
        # humans. The case where no override exists is covered by the test above, which runs with no
        # rows in the overrides table.
        merged_person_id = uuid.uuid4()
        self._override(merged_person_id, version=1)

        assert self._select("person_id, person.id, event_person_id") == [
            (merged_person_id, merged_person_id, self.person_id)
        ]

    def test_person_id_follows_the_latest_override_version(self):
        # A distinct_id collects one override row per merge, so the read has to pick the highest version.
        # Point the join at `raw_person_distinct_id_overrides` instead of the deduplicating view and the
        # row comes back once per override, which is also how a fan-out in the join would show up.
        merged_person_id = uuid.uuid4()
        self._override(uuid.uuid4(), version=1)
        self._override(merged_person_id, version=2)

        assert self._select("person_id, person.id") == [(merged_person_id, merged_person_id)]

    def test_deleted_override_falls_back_to_the_stored_person(self):
        # A merge that is undone writes a tombstone rather than removing the row. Drop the `is_deleted`
        # handling from the read and the evaluation stays attributed to a person it no longer belongs to.
        self._override(uuid.uuid4(), version=1)
        self._override(uuid.uuid4(), version=2, is_deleted=True)

        assert self._select("person_id, person.id") == [(self.person_id, self.person_id)]

    @parameterized.expand(
        [
            ("no_person", "flag_key", False),
            ("person_id", "person_id", True),
            ("person_dot_id", "person.id", True),
            ("person_properties", "person.properties.email", False),
        ]
    )
    def test_query_joins_only_the_tables_its_person_fields_need(self, _name: str, columns: str, joins_overrides: bool):
        # The overrides join is the expensive half of the correction. A persons join does not fit in memory on
        # the largest teams. A test account filter on a person property must therefore read the stored properties.
        clickhouse = self._execute(columns).clickhouse

        assert ("person_distinct_id_overrides" in clickhouse) == joins_overrides
        assert "FROM person " not in clickhouse

    @parameterized.expand(
        [
            ("properties_on_events", PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS, "merged"),
            ("no_override", PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS, "stored"),
            # `SELECT *` leaves out `person_id`, as on events, because its INNER JOIN would drop this personless row.
            ("disabled", PersonsOnEventsMode.DISABLED, None),
        ]
    )
    def test_asterisk_carries_the_mode_person_and_no_second_person_column(
        self, _name: str, persons_on_events_mode: PersonsOnEventsMode, expected_person: str | None
    ):
        # Let the stored column into the expansion and it takes the slot `person_id` held, so the SQL
        # editor's default query shifts every later column and shows two person ids that disagree.
        merged_person_id = uuid.uuid4()
        self._override(merged_person_id, version=1)
        properties_on_events_columns = (
            self._execute(
                "*",
                modifiers=HogQLQueryModifiers(
                    personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
                ),
            ).columns
            or []
        )

        response = self._execute("*", modifiers=HogQLQueryModifiers(personsOnEventsMode=persons_on_events_mode))
        columns = response.columns or []

        assert "flag_evaluation_person_id" not in columns
        assert "merged_person_id" not in columns
        assert "flag_evaluation_response" not in columns
        assert len(response.results) == 1
        if expected_person is None:
            assert columns == [column for column in properties_on_events_columns if column != "person_id"]
        else:
            assert columns == properties_on_events_columns
            expected_person_id = merged_person_id if expected_person == "merged" else self.person_id
            assert response.results[0][columns.index("person_id")] == expected_person_id
        # The fields copied from events exist only so that filters resolve. They must not reach the expansion.
        assert not [column for column in columns if column.startswith(("$virt_", "elements_chain", "$session_id"))]

    def test_catalog_lists_response_as_nullable(self):
        # Schema discovery reads the declared nullability, not the expression's type.
        with patch(
            "products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled",
            return_value=True,
        ):
            results = execute_hogql_query(
                "SELECT column_name, is_nullable FROM system.information_schema.columns "
                "WHERE table_name = 'posthog.flag_evaluations' AND column_name IN ('response', 'flag_key')",
                team=self.team,
                user=self.user,
            ).results

        assert {name: bool(nullable) for name, nullable in results or []} == {"response": True, "flag_key": False}

    @parameterized.expand(
        [
            ("event", "properties", "count", PropertyDefinition.Type.EVENT),
            ("person", "person.properties", "age", PropertyDefinition.Type.PERSON),
        ]
    )
    def test_numeric_property_compares_as_a_number(self, _name: str, blob_field: str, name: str, property_type):
        # Drop this table from any of the property-type dispatches and the read stays a String, so
        # the comparison no longer answers the numeric question.
        PropertyDefinition.objects.create(
            team=self.team,
            name=name,
            property_type="Numeric",
            type=property_type,
        )

        assert self._select(f"{blob_field}.{name} > 9") == [(True,)]

    @parameterized.expand(
        [
            ("flag_key", "flag_key", "$feature_flag", "probe-flag"),
            ("response", "response", "$feature_flag_response", "variant-x"),
            ("raw_response", "flag_evaluation_response", "$feature_flag_response", "variant-x"),
            ("session_id", "session_id", "$session_id", SESSION_ID),
            ("request_id", "request_id", "$feature_flag_request_id", "req-456"),
            ("group_key", "`$group_0`", "$group_0", "acme"),
            ("group_key_through_goe", "goe_0.key", "$group_0", "acme"),
        ]
    )
    def test_column_copying_a_restricted_property_reads_and_filters_as_null(
        self, _name: str, column: str, source_property: str, stored_value: str
    ):
        # These columns hold a second copy of the property, so masking the property paths alone leaves the
        # value readable here. The filter matters as much as the read: an unmasked column narrows a value
        # down through which rows come back, without ever selecting it.
        self._restrict(source_property, PropertyDefinition.Type.EVENT)

        assert self._select(column) == [(None,)]
        assert self._select("uuid", where=f" AND {column} = '{stored_value}'") == []
        # A masked read is a SQL NULL. `NULL != 'x'` and `NULL NOT IN (...)` evaluate to NULL too.
        # ClickHouse's WHERE treats NULL as false unless the printer wraps the comparison in `ifNull(...)`.
        # The row must still come back on a negated comparison, matching the equivalent `properties.<key>` read.
        assert self._select("uuid", where=f" AND {column} != '{stored_value}'") == [(self.row_uuid,)]
        assert self._select("uuid", where=f" AND {column} NOT IN ('{stored_value}')") == [(self.row_uuid,)]

    @parameterized.expand(
        [
            (f"{kind}_{read}", blob_field, restricted, stored_value, property_type, unrestricted, mode)
            for kind, blob_field, restricted, stored_value, property_type, unrestricted in [
                ("event", "properties", "probe", EVENT_PROBE, PropertyDefinition.Type.EVENT, "$feature_flag"),
                ("person", "person.properties", "email", "probe@example.com", PropertyDefinition.Type.PERSON, "plan"),
            ]
            for read, mode in [("json", PropertyGroupsMode.DISABLED), ("map", PropertyGroupsMode.OPTIMIZED)]
        ]
    )
    def test_restricted_property_is_hidden_from_both_read_paths(
        self,
        _name: str,
        blob_field: str,
        restricted: str,
        stored_value: str,
        property_type,
        unrestricted: str,
        mode: PropertyGroupsMode,
    ):
        # The explicit read lowers to a NULL constant and the blob read is scrubbed by the printer.
        # Both consult the same dispatch, so a table dropped from it leaks through both.
        # A filter that reads the map would reveal the value through the rows it returns.
        self._restrict(restricted, property_type)
        modifiers = HogQLQueryModifiers(propertyGroupsMode=mode)

        assert self._execute(f"{blob_field}.{restricted}", modifiers=modifiers).results == [(None,)]
        assert self._execute("uuid", f" AND {blob_field}.{restricted} = '{stored_value}'", modifiers).results == []

        blob = json.loads(self._execute(blob_field, modifiers=modifiers).results[0][0])

        assert restricted not in blob
        assert unrestricted in blob

    @parameterized.expand(
        [(name, prop, expected_rows, False) for name, prop, expected_rows in FILTER_CASES]
        # The events list and the joined persons mode read `person` through a persons join instead of the stored
        # properties.
        + [
            (f"{name}_persons_join", prop, expected_rows, True)
            for name, prop, expected_rows in FILTER_CASES
            if name == "person"
        ]
    )
    def test_filter_resolves_with_and_without_the_persons_join(
        self, _name: str, prop, expected_rows: int, joins_persons: bool
    ):
        # Insights on most teams read the table without the persons join. A test account filter of any type must resolve
        # there too, or every flag calls insight that filters out test accounts fails.
        create_person(team=self.team, uuid=str(self.person_id), properties={"email": "probe@example.com"})
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
            created_at=self.occurred_at - timedelta(days=1),
        )
        create_group(team_id=self.team.pk, group_type_index=0, group_key="acme", properties={"industry": "software"})
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="probe-distinct-id",
            timestamp=self.occurred_at,
            properties={"$session_id": SESSION_ID, "$current_url": "https://example.com/pricing"},
        )
        flush_persons_and_events()

        with patch(
            "products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled",
            return_value=True,
        ):
            database = Database.create_for(team=self.team)
            if joins_persons:
                join_persons_to_flag_evaluations(database, person_id_field="merged_person_id")
            response = execute_hogql_query(
                f"SELECT {', '.join(SELECT_STAR_FROM_EVENTS_FIELDS)} FROM posthog.flag_evaluations AS flag_evaluations "
                "WHERE uuid = {row_uuid} AND {filter}",
                team=self.team,
                placeholders={
                    "row_uuid": ast.Constant(value=self.row_uuid),
                    "filter": property_to_expr(prop, self.team),
                },
                context=HogQLContext(
                    team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True, database=database
                ),
            )

        assert len(response.results) == expected_rows

    def test_cohort_filter_resolves_against_the_person_id_expression(self):
        # A test account filter can exclude a cohort, which compiles to `person_id NOT IN COHORT`. On this table
        # `person_id` is the override-corrected expression, not a stored column.
        cohort = Cohort.objects.create(team=self.team, is_static=True)
        insert_static_cohort([self.person_id], cohort.pk, team_id=self.team.pk)

        assert self._select("uuid", where=f" AND person_id IN COHORT {cohort.pk}") == [(self.row_uuid,)]
        assert self._select("uuid", where=f" AND person_id NOT IN COHORT {cohort.pk}") == []

    @parameterized.expand(
        [
            ("unaliased", "posthog.flag_evaluations", "", True),
            ("events_list_alias", "posthog.flag_evaluations AS flag_evaluations", "", True),
            # Cloned into the key subquery, a group field resolves the same groups join again and recurses.
            (
                "qualified_group_filter",
                "posthog.flag_evaluations",
                " AND posthog.flag_evaluations.group_0.properties.industry = 'software'",
                False,
            ),
        ]
    )
    def test_group_join_reads_only_the_groups_of_the_matched_rows(
        self, _name: str, source: str, where: str, key_bound: bool
    ):
        # Without the key bound, the groups subquery reads every group of the type that the team has.
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
            created_at=self.occurred_at - timedelta(days=1),
        )
        create_group(team_id=self.team.pk, group_type_index=0, group_key="acme", properties={"industry": "software"})

        response = self._execute(
            "group_0.properties.industry", where=f"{where} AND timestamp >= now() - INTERVAL 1 DAY", source=source
        )

        assert ("globalIn(key," in response.clickhouse) == key_bound
        assert response.results == [("software",)]

    def test_group_join_of_a_swapped_events_scan_reads_only_the_groups_of_the_matched_rows(self):
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
            created_at=self.occurred_at - timedelta(days=1),
        )
        create_group(team_id=self.team.pk, group_type_index=0, group_key="acme", properties={"industry": "software"})

        response = self._query_events(f"SELECT group_0.properties.industry FROM events WHERE {FLAG_CALL_CONJUNCTS}")

        assert response.clickhouse is not None
        assert "FROM flag_evaluations" in response.clickhouse
        assert "globalIn(key," in response.clickhouse
        assert response.results == [("software",)]

    @parameterized.expand(
        [
            (
                "group_of_joined_table",
                "SELECT fe.group_0.properties.industry FROM events "
                "JOIN posthog.flag_evaluations AS fe ON fe.distinct_id = events.distinct_id "
                "WHERE events.timestamp >= now() - INTERVAL 1 DAY",
                False,
            ),
            (
                "where_references_joined_table",
                "SELECT flag_evaluations.group_0.properties.industry FROM posthog.flag_evaluations AS flag_evaluations "
                "JOIN events AS e ON e.distinct_id = flag_evaluations.distinct_id "
                "WHERE flag_evaluations.timestamp >= now() - INTERVAL 1 DAY AND e.event = '$pageview'",
                False,
            ),
            (
                "where_names_only_the_outer_table",
                "SELECT flag_evaluations.group_0.properties.industry FROM posthog.flag_evaluations AS flag_evaluations "
                "JOIN events AS e ON e.distinct_id = flag_evaluations.distinct_id "
                "WHERE flag_evaluations.timestamp >= now() - INTERVAL 1 DAY",
                True,
            ),
        ]
    )
    def test_group_join_with_an_explicit_join_reads_the_groups_of_the_right_rows(
        self, _name: str, query: str, key_bound: bool
    ):
        # The outer WHERE bounds only the outer table's rows. It can also name the joined table. A key bound is
        # correct only for a group of the outer table and a WHERE that names no other table.
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
            created_at=self.occurred_at - timedelta(days=1),
        )
        create_group(team_id=self.team.pk, group_type_index=0, group_key="acme", properties={"industry": "software"})
        _create_event(team=self.team, event="$pageview", distinct_id="probe-distinct-id", timestamp=self.occurred_at)
        flush_persons_and_events()

        with patch(
            "products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled",
            return_value=True,
        ):
            response = execute_hogql_query(
                query,
                team=self.team,
                context=HogQLContext(team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True),
                pretty=False,
            )

        assert response.clickhouse is not None
        assert ("globalIn(key," in response.clickhouse) == key_bound
        assert response.results == [("software",)]

    def test_session_join_reads_only_sessions_near_the_query_date_range(self):
        # Without the date bound, the sessions subquery aggregates every session the team has.
        clickhouse = self._execute(
            "session.$entry_current_url", where=" AND timestamp >= now() - INTERVAL 1 DAY"
        ).clickhouse

        assert f"toIntervalDay({SESSION_BUFFER_DAYS})" in clickhouse

    def test_flag_call_query_on_events_reads_no_flag_evaluations_when_reads_are_forced_to_events(self):
        assert self._query_events(FLAG_CALLS_ON_EVENTS, rewrite=False).results == [(0,)]

    @parameterized.expand(
        [
            ("unaliased", FLAG_CALLS_ON_EVENTS, [(1,)]),
            (
                "qualified_without_an_alias",
                "SELECT count() FROM events WHERE events.event = '$feature_flag_called' "
                "AND events.properties.$feature_flag = 'probe-flag' AND events.timestamp >= now() - INTERVAL 7 DAY",
                [(1,)],
            ),
            (
                "aliased",
                "SELECT count() FROM events AS e WHERE e.event = '$feature_flag_called' "
                "AND e.properties.$feature_flag = 'probe-flag' AND e.timestamp >= now() - INTERVAL 7 DAY",
                [(1,)],
            ),
            (
                "posthog_events_qualified_without_an_alias",
                "SELECT count(posthog.events.uuid) FROM posthog.events "
                "WHERE posthog.events.event = '$feature_flag_called' "
                "AND posthog.events.properties.$feature_flag = 'probe-flag' "
                "AND posthog.events.timestamp >= now() - INTERVAL 7 DAY",
                [(1,)],
            ),
            (
                "posthog_events_as_one_quoted_name",
                f"SELECT count(`posthog.events`.uuid) FROM `posthog.events` WHERE {FLAG_CALL_CONJUNCTS}",
                [(1,)],
            ),
            (
                "posthog_events_qualified_with_a_join",
                "SELECT count() FROM posthog.events JOIN (SELECT 'probe-distinct-id' AS d) AS s "
                "ON posthog.events.distinct_id = s.d WHERE posthog.events.event = '$feature_flag_called' "
                "AND posthog.events.properties.$feature_flag = 'probe-flag' "
                "AND posthog.events.timestamp >= now() - INTERVAL 7 DAY",
                [(1,)],
            ),
            (
                "alias_named_flag_key_read_back",
                "SELECT properties.$feature_flag AS flag_key, count() FROM events "
                f"WHERE {FLAG_CALL_CONJUNCTS} GROUP BY flag_key",
                [("probe-flag", 1)],
            ),
            ("element_column", f"SELECT elements_chain FROM events WHERE {FLAG_CALL_CONJUNCTS}", [("",)]),
            ("subquery_in_from", f"SELECT count() FROM (SELECT uuid FROM events WHERE {FLAG_CALL_CONJUNCTS})", [(1,)]),
            (
                "beside_a_qualified_read_of_a_cte_named_posthog_events",
                f"WITH `posthog.events` AS (SELECT uuid FROM events WHERE {PAGEVIEW_CONJUNCTS}) "
                f"SELECT count() FROM events WHERE {FLAG_CALL_CONJUNCTS} "
                "AND uuid NOT IN (SELECT posthog.events.uuid FROM posthog.events)",
                [(1,)],
            ),
            (
                "unqualified_reads_beside_a_joined_subquery",
                "SELECT count() FROM events JOIN (SELECT 'probe-distinct-id' AS id) AS d ON events.distinct_id = d.id "
                f"WHERE {FLAG_CALL_CONJUNCTS}",
                [(1,)],
            ),
            (
                "cte",
                f"WITH calls AS (SELECT uuid FROM events WHERE {FLAG_CALL_CONJUNCTS}) SELECT count() FROM calls",
                [(1,)],
            ),
            (
                "body_of_a_cte_named_events",
                f"WITH events AS (SELECT uuid FROM events WHERE {FLAG_CALL_CONJUNCTS}) SELECT count() FROM events",
                [(1,)],
            ),
            (
                "subquery_in_an_expression",
                f"SELECT count() FROM events WHERE {PAGEVIEW_CONJUNCTS} "
                f"AND distinct_id IN (SELECT distinct_id FROM events WHERE {FLAG_CALL_CONJUNCTS})",
                [(1,)],
            ),
            (
                "union_members",
                f"SELECT 'calls', count() FROM events WHERE {FLAG_CALL_CONJUNCTS} "
                f"UNION ALL SELECT 'pageviews', count() FROM events WHERE {PAGEVIEW_CONJUNCTS}",
                [("calls", 1), ("pageviews", 1)],
            ),
            (
                "type_cast",
                f"SELECT CAST(({FLAG_CALLS_ON_EVENTS}) AS String)",
                [("1",)],
            ),
            (
                "filters_placeholder",
                "SELECT count() FROM events WHERE event = '$feature_flag_called' "
                "AND properties.$feature_flag = 'probe-flag' AND {filters}",
                [(1,)],
                HogQLFilters(dateRange=DateRange(date_from="-7d")),
            ),
        ]
    )
    def test_each_select_on_events_reads_flag_evaluations_on_its_own(
        self, _name: str, query: str, expected: list[tuple], filters: HogQLFilters | None = None
    ):
        _create_event(team=self.team, event="$pageview", distinct_id="probe-distinct-id", timestamp=self.occurred_at)
        flush_persons_and_events()

        assert sorted(self._query_events(query, filters=filters).results) == expected

    @parameterized.expand(
        [
            (
                "query_built_without_source_positions",
                clear_locations(parse_select(FLAG_CALLS_AFTER_A_JOIN)),
                [(1,)],
            ),
            (
                "union_of_one_select_object_twice",
                ast.SelectSetQuery.create_from_queries([parse_select(FLAG_CALLS_AFTER_A_JOIN)] * 2, "UNION ALL"),
                [(1,), (1,)],
            ),
            (
                "union_of_one_parsed_template_twice",
                ast.SelectSetQuery.create_from_queries(
                    [
                        parse_select(FLAG_CALLS_AFTER_A_JOIN),
                        parse_select(FLAG_CALLS_AFTER_A_JOIN),
                    ],
                    "UNION ALL",
                ),
                [(1,), (1,)],
            ),
            ("events_after_another_table", FLAG_CALLS_AFTER_A_JOIN, [(1,)]),
            (
                "self_join_with_both_sides_pinned",
                "SELECT count() FROM events AS a JOIN events AS b ON a.uuid = b.uuid "
                "WHERE a.event = '$feature_flag_called' AND b.event = '$feature_flag_called' "
                "AND a.timestamp >= now() - INTERVAL 7 DAY",
                [(1,)],
            ),
            (
                "unqualified_prewhere_next_to_a_join",
                f"SELECT count() FROM events AS e JOIN {PROBE_DISTINCT_IDS} ON e.distinct_id = d.id "
                "PREWHERE event = '$feature_flag_called' WHERE timestamp >= now() - INTERVAL 7 DAY",
                [(1,)],
            ),
            (
                "scan_in_a_subquery",
                f"SELECT * FROM ({FLAG_CALLS_AFTER_A_JOIN})",
                [(1,)],
            ),
            (
                "scan_in_a_type_cast",
                f"SELECT ({FLAG_CALLS_AFTER_A_JOIN})::String",
                [("1",)],
            ),
            (
                "scan_in_a_cte_body",
                f"WITH calls AS ({FLAG_CALLS_AFTER_A_JOIN}) SELECT * FROM calls",
                [(1,)],
            ),
            (
                "filter_on_an_alias_of_event",
                "SELECT event AS name, count() FROM events "
                "WHERE name = '$feature_flag_called' AND timestamp >= now() - INTERVAL 7 DAY GROUP BY name",
                [("$feature_flag_called", 1)],
            ),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_scan_that_only_resolution_shows_reads_flag_calls_swaps_once_events_gets_no_flag_calls(
        self, _name: str, query: str | ast.SelectQuery | ast.SelectSetQuery, expected: list[tuple]
    ):
        mode = FlagEvaluationsMode.READ_FLAG_EVALUATIONS
        assert (
            self._query_events(query, mode=mode).clickhouse
            == self._query_events(query, rewrite=False, mode=mode).clickhouse
        )
        assert self._query_events(query).results == expected

    @parameterized.expand(
        [
            ("window_id", "$window_id"),
            ("event_person_id", "event_person_id"),
            ("pdi", "pdi.person_id"),
            ("group_key", "goe_0.key"),
            ("group_properties", "group_0.properties.industry"),
        ]
    )
    def test_query_reading_an_events_only_name_reads_flag_evaluations(self, _name: str, field: str):
        # pdi is an inner join on distinct_id, as on events.
        create_person(team=self.team, distinct_ids=["probe-distinct-id"])
        self._create_events_only_flag_call()

        results = self._query_events(f"SELECT distinct_id, {field} FROM events WHERE {FLAG_CALL_CONJUNCTS}").results

        assert [row[0] for row in results] == ["probe-distinct-id"]

    @parameterized.expand(
        [
            ("joined", PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED, True, False, CURRENT_EMAIL),
            (
                "properties_on_events",
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
                True,
                True,
                STORED_EMAIL,
            ),
            ("no_override", PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS, False, False, STORED_EMAIL),
            ("disabled", PersonsOnEventsMode.DISABLED, True, False, CURRENT_EMAIL),
            ("disabled_posthog_events", PersonsOnEventsMode.DISABLED, True, False, CURRENT_EMAIL, "posthog.events"),
        ]
    )
    def test_swapped_person_fields_read_as_events_does_under_the_persons_on_events_mode(
        self,
        _name: str,
        persons_on_events_mode: PersonsOnEventsMode,
        person_id_reads_merge: bool,
        poe_id_reads_merge: bool,
        expected_email: str,
        source: str = "events",
    ):
        # The person merged into another one after the call. The squash has not rewritten the stored person_id.
        merged_person_id = uuid.uuid4()
        self._override(merged_person_id, version=1)
        create_person(
            team=self.team,
            uuid=str(self.person_id),
            distinct_ids=["probe-distinct-id"],
            properties={"email": "before-merge@example.com"},
        )
        merged_person = create_person(team=self.team, uuid=str(merged_person_id), properties={"email": CURRENT_EMAIL})
        _create_event(
            team=self.team,
            event="$feature_flag_called",
            distinct_id="probe-distinct-id",
            timestamp=self.occurred_at,
            properties={"$feature_flag": "probe-flag"},
            event_uuid=str(self.row_uuid),
            person_id=self.person_id,
            person_properties={"email": STORED_EMAIL},
        )
        flush_persons_and_events()
        add_distinct_id(person=merged_person, distinct_id="probe-distinct-id", version=1)
        query = (
            f"SELECT person_id, person.id, poe.id, person.properties.email FROM {source} WHERE {FLAG_CALL_CONJUNCTS}"
        )
        modifiers = HogQLQueryModifiers(personsOnEventsMode=persons_on_events_mode)

        swapped = self._query_events(query, modifiers=modifiers)

        expected_person_id = merged_person_id if person_id_reads_merge else self.person_id
        expected_poe_id = merged_person_id if poe_id_reads_merge else self.person_id
        assert swapped.clickhouse is not None
        assert "FROM flag_evaluations" in swapped.clickhouse
        assert swapped.results == [(expected_person_id, expected_person_id, expected_poe_id, expected_email)]
        assert swapped.results == self._query_events(query, rewrite=False, modifiers=modifiers).results

    @parameterized.expand(
        [
            (
                "event_time_group_properties",
                f"SELECT distinct_id, goe_0.properties FROM events WHERE {FLAG_CALL_CONJUNCTS}",
                "reads something that table doesn't have",
            ),
            ("select_star", f"SELECT * FROM events WHERE {FLAG_CALL_CONJUNCTS}", "selects \\* or COLUMNS"),
            (
                "with_name_that_a_flag_evaluations_column_shadows",
                f"WITH 'all calls' AS flag_key SELECT flag_key FROM events WHERE {FLAG_CALL_CONJUNCTS}",
                "a name in it would read a different column",
            ),
            (
                "columns_inside_an_expression",
                f"SELECT tuple(*COLUMNS('^(created|inserted)_at$')) FROM events WHERE {FLAG_CALL_CONJUNCTS}",
                "a name in it would read a different column",
            ),
            (
                "posthog_events_qualifier_that_a_joined_column_takes",
                "SELECT count() FROM posthog.events "
                "JOIN (SELECT distinct_id AS d, properties AS posthog FROM events) AS s ON distinct_id = s.d "
                "WHERE posthog.events.event = '$feature_flag_called' "
                "AND posthog.events.properties.$feature_flag = 'probe-flag' "
                "AND posthog__events.timestamp >= now() - INTERVAL 7 DAY",
                "starts with posthog.events reads another table",
            ),
            (
                "select_star_next_to_a_join",
                f"SELECT e.* FROM events AS e JOIN {PROBE_DISTINCT_IDS} ON e.distinct_id = d.id "
                f"WHERE {FLAG_CALL_CONJUNCTS}",
                "selects \\* or COLUMNS",
            ),
            (
                "posthog_events_next_to_a_join",
                FLAG_CALLS_AFTER_A_JOIN.replace("JOIN events AS e", "JOIN posthog.events AS e"),
                "it reads events in a shape that can't be moved",
            ),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_query_flag_evaluations_cannot_answer_reads_events_until_events_gets_no_flag_calls(
        self,
        _name: str,
        query: str,
        error: str,
    ):
        modifiers = HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS)
        mode = FlagEvaluationsMode.READ_FLAG_EVALUATIONS
        assert (
            self._query_events(query, modifiers=modifiers, mode=mode).clickhouse
            == self._query_events(query, rewrite=False, modifiers=modifiers).clickhouse
        )
        with self.assertRaisesRegex(QueryError, error):
            self._query_events(query, modifiers=modifiers)

    @parameterized.expand(
        [
            (
                "select_star",
                "WITH events AS (SELECT event, distinct_id FROM posthog.flag_evaluations) "
                "SELECT * FROM events WHERE event = '$feature_flag_called'",
            ),
            (
                "flag_call_filters",
                "WITH events AS (SELECT uuid, event, properties, timestamp FROM posthog.flag_evaluations) "
                f"SELECT uuid FROM events WHERE {FLAG_CALL_CONJUNCTS}",
            ),
            (
                "root_cte_in_a_union_branch",
                "WITH events AS (SELECT uuid, event, properties, timestamp FROM posthog.flag_evaluations) "
                f"SELECT uuid FROM events WHERE {FLAG_CALL_CONJUNCTS} "
                f"UNION ALL SELECT uuid FROM events WHERE {FLAG_CALL_CONJUNCTS}",
            ),
            (
                "subquery",
                "WITH events AS (SELECT uuid, event, properties, timestamp FROM posthog.flag_evaluations) "
                f"SELECT count() FROM (SELECT uuid FROM events WHERE {FLAG_CALL_CONJUNCTS})",
            ),
            (
                "select_star_excluding_flag_calls",
                "SELECT * FROM events WHERE event != '$feature_flag_called' AND timestamp >= now() - INTERVAL 7 DAY",
            ),
            # A query that mixes flag calls with other events reads the union unless FLAG_EVALUATIONS_UNION_DISABLED is on.
            (
                "select_star_of_flag_calls_and_other_events_with_the_union_disabled",
                "SELECT * FROM events WHERE event IN ('$feature_flag_called', '$pageview') "
                "AND timestamp >= now() - INTERVAL 7 DAY",
                True,
            ),
            (
                "flag_call_filter_on_a_joined_table",
                "SELECT count() FROM events AS e "
                "JOIN (SELECT '$feature_flag_called' AS event, 'probe-distinct-id' AS id) AS d "
                "ON e.distinct_id = d.id WHERE d.event = '$feature_flag_called' AND timestamp >= now() - INTERVAL 7 DAY",
            ),
            (
                "flag_calls_and_other_events_next_to_a_join_with_the_union_disabled",
                f"SELECT count() FROM events AS e JOIN {PROBE_DISTINCT_IDS} ON e.distinct_id = d.id "
                "WHERE event IN ('$feature_flag_called', '$pageview') AND timestamp >= now() - INTERVAL 7 DAY",
                True,
            ),
            (
                "cte_named_posthog_events",
                "WITH `posthog.events` AS (SELECT uuid, event, properties, timestamp FROM posthog.flag_evaluations) "
                f"SELECT uuid FROM posthog.events WHERE {FLAG_CALL_CONJUNCTS}",
            ),
        ]
    )
    def test_query_that_does_not_read_only_flag_calls_from_events_is_unchanged_once_events_gets_no_flag_calls(
        self, _name: str, query: str, union_disabled: bool = False
    ):
        with override_instance_config("FLAG_EVALUATIONS_UNION_DISABLED", union_disabled):
            assert self._query_events(query).clickhouse == self._query_events(query, rewrite=False).clickhouse

    # The inline cohort mixes flag calls with other events, so it reads the union unless the union is disabled.
    def test_scan_that_the_resolver_adds_reads_events_once_events_gets_no_flag_calls(self):
        query = _create_flag_calls_cohort(self.team)
        modifiers = HogQLQueryModifiers(inlineCohortCalculation=InlineCohortCalculation.ALWAYS)

        with override_instance_config("FLAG_EVALUATIONS_UNION_DISABLED", True):
            assert (
                self._query_events(query, modifiers=modifiers).clickhouse
                == self._query_events(query, rewrite=False, modifiers=modifiers).clickhouse
            )

    def test_query_reading_event_that_another_source_has_raises_instead_of_reading_flag_evaluations(self):
        query = (
            "SELECT count() FROM events JOIN (SELECT distinct_id, event FROM events) AS calls "
            f"ON events.distinct_id = calls.distinct_id WHERE {FLAG_CALL_CONJUNCTS}"
        )
        with self.assertRaisesRegex(QueryError, "Ambiguous query"):
            self._query_events(query)

    def _create_event_name_sources(self) -> None:
        _create_event(team=self.team, event="$pageview", distinct_id="probe-distinct-id", timestamp=self.occurred_at)
        self._create_events_only_flag_call()
        self._create_view("event_names", "SELECT distinct_id, event AS name FROM events", ("distinct_id", "name"))
        self._create_view("event_kinds", "SELECT event AS name, event AS category FROM events", ("name", "category"))
        self._create_view("event_rows", "SELECT distinct_id, event FROM events", ("distinct_id", "event"))
        self._create_view(
            "labels",
            "SELECT distinct_id, '$feature_flag_called' AS label FROM events WHERE event = '$pageview'",
            ("distinct_id", "label"),
        )
        for source, field, view, source_key, view_key in [
            ("events", "related", "event_names", "distinct_id", "distinct_id"),
            ("event_names", "kind", "event_kinds", "name", "name"),
            ("events", "keyed", "event_names", "if(event = '$feature_flag_called', distinct_id, '')", "distinct_id"),
            ("events", "labeled", "labels", "distinct_id", "distinct_id"),
        ]:
            DataWarehouseJoin.objects.create(
                team=self.team,
                source_table_name=source,
                source_table_key=source_key,
                joining_table_name=view,
                joining_table_key=view_key,
                field_name=field,
            )
        for field_name, expression in [("wanted_name", "'$feature_flag_called'"), ("event_name", "event")]:
            DataWarehouseExpression.objects.for_team(self.team.pk).create(
                team=self.team, table_name="events", field_name=field_name, expression=expression
            )
        _create_flag_calls_expression(self.team)
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="key", access_secret="secret")
        for name, query in [
            (
                "materialized_event_names",
                "SELECT distinct_id, event AS name, '$feature_flag_called' AS wanted FROM events",
            ),
            (
                "materialized_unreadable",
                "SELECT distinct_id, event AS name FROM no_such_table WHERE event = '$feature_flag_called'",
            ),
            ("materialized_labels", "SELECT distinct_id, label FROM labels"),
            ("materialized_wanted_names", "SELECT distinct_id, event AS name, wanted_name AS wanted FROM events"),
            (
                "materialized_call_flags",
                "SELECT distinct_id, event = '$feature_flag_called' AS is_call FROM (SELECT distinct_id, event FROM events)",
            ),
            (
                "materialized_kept_flags",
                "SELECT distinct_id, event != '$feature_flag_called' AS kept FROM (SELECT distinct_id, event FROM events)",
            ),
            ("materialized_call_rows", "SELECT * FROM events WHERE event = '$feature_flag_called'"),
            ("materialized_lowered_names", "SELECT distinct_id, lower(event) FROM events"),
            ("materialized_self", "SELECT distinct_id, name FROM materialized_self"),
        ]:
            table = DataWarehouseTable.objects.create(
                team=self.team,
                name=f"{name}_table",
                format="Parquet",
                url_pattern=f"https://bucket.example.com/{name}/*",
                credential=credential,
                columns=MATERIALIZED_VIEW_COLUMNS,
            )
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=name,
                query={"kind": "HogQLQuery", "query": query},
                columns=MATERIALIZED_VIEW_COLUMNS,
                table=table,
                is_materialized=True,
                status=DataWarehouseSavedQuery.Status.COMPLETED,
            )

    @parameterized.expand(
        [
            ("subquery", "SELECT count() FROM (SELECT event FROM events) WHERE event = '$feature_flag_called'"),
            ("view", "SELECT count() FROM event_rows WHERE event = '$feature_flag_called'"),
            (
                "cte",
                "WITH e AS (SELECT event FROM events) SELECT count() FROM e WHERE event = '$feature_flag_called'",
            ),
            ("expression_naming_flag_calls", "SELECT count() FROM events WHERE event = wanted_name"),
            ("expression_reading_event", "SELECT countIf(event_name = '$feature_flag_called') FROM events"),
            ("expression_reading_flag_calls_after_a_join", "SELECT flag_calls FROM events"),
            ("join_to_a_view", f"SELECT countIf(related.name = '$feature_flag_called') {PAGEVIEWS}"),
            (
                "join_to_a_view_compared_with_a_with_alias",
                f"WITH '$feature_flag_called' AS target SELECT countIf(related.name = target) {PAGEVIEWS}",
            ),
            (
                "join_to_a_view_in_a_lambda",
                f"SELECT countIf(arrayExists(n -> n = '$feature_flag_called', [related.name])) {PAGEVIEWS}",
            ),
            (
                "join_to_a_view_in_a_subquery_of_names",
                f"SELECT countIf(related.name IN (SELECT '$feature_flag_called')) {PAGEVIEWS}",
            ),
            (
                "join_to_a_view_in_a_function",
                f"SELECT countIf(toString(related.name) = '$feature_flag_called') {PAGEVIEWS}",
            ),
            (
                "join_to_a_view_in_json",
                "SELECT countIf(JSONExtractString(toJSONString(map('kind', related.name)), 'kind') = "
                f"'$feature_flag_called') {PAGEVIEWS}",
            ),
            ("join_to_a_view_in_has", f"SELECT countIf(has([related.name], '$feature_flag_called')) {PAGEVIEWS}"),
            (
                "exclusion_compared_with_false",
                f"SELECT countIf((related.name != '$feature_flag_called') = false) {PAGEVIEWS}",
            ),
            ("select_column", f"SELECT related.name = '$feature_flag_called' {PAGEVIEWS}"),
            ("negated_exclusion", "SELECT count() FROM event_rows WHERE NOT (event != '$feature_flag_called')"),
            (
                "on_clause_of_a_join",
                "SELECT count() FROM events AS a JOIN events AS b "
                "ON a.uuid = b.uuid AND b.related.name = '$feature_flag_called' WHERE a.event = '$pageview'",
            ),
            ("two_joins", f"SELECT countIf(related.kind.category = '$feature_flag_called') {PAGEVIEWS}"),
            ("join_key", "SELECT count() FROM events WHERE keyed.name != ''"),
            ("materialized_view", "SELECT count() FROM materialized_event_names WHERE name = '$feature_flag_called'"),
            ("materialized_view_naming_flag_calls", "SELECT count() FROM materialized_event_names WHERE name = wanted"),
            (
                "materialized_view_reading_an_expression_field",
                "SELECT count() FROM materialized_wanted_names WHERE name = wanted",
            ),
            ("materialized_view_of_a_flag_call_comparison", "SELECT countIf(is_call) FROM materialized_call_flags"),
            (
                "materialized_view_column_without_an_alias",
                "SELECT count() FROM materialized_lowered_names WHERE `lower(event)` = '$feature_flag_called'",
            ),
            (
                "materialized_view_reading_itself",
                "SELECT count() FROM materialized_self WHERE name = '$feature_flag_called'",
            ),
            (
                "materialized_view_that_does_not_compile",
                "SELECT count() FROM materialized_unreadable WHERE name = '$feature_flag_called'",
            ),
            ("column_alias", "SELECT count() FROM events AS e(u, name) WHERE e.name = '$feature_flag_called'"),
            (
                "cte_under_an_alias",
                "WITH e AS (SELECT event FROM events) SELECT count() FROM e AS x WHERE x.event = '$feature_flag_called'",
            ),
            ("exclusion_as_an_output", "SELECT event != '$feature_flag_called' FROM event_rows"),
            ("named_exclusion_negated", f"SELECT countIf(NOT kept) FROM {KEPT_EXCLUSION}"),
            ("named_exclusion_inverted_by_a_function", f"SELECT countIf(if(kept, 0, 1)) FROM {KEPT_EXCLUSION}"),
            ("named_exclusion_in_a_group_by", f"SELECT count() FROM {KEPT_EXCLUSION} GROUP BY kept"),
            (
                "negated_or_with_an_exclusion",
                "SELECT count() FROM event_rows WHERE NOT (distinct_id = '' OR event != '$feature_flag_called')",
            ),
            (
                "output_of_a_nested_union",
                "SELECT 0 UNION ALL (SELECT event = '$feature_flag_called' FROM (SELECT event FROM events) UNION ALL SELECT 1)",
            ),
            (
                "union_all_subquery",
                "SELECT count() FROM (SELECT '$pageview' AS event UNION ALL SELECT event FROM events) "
                "WHERE event = '$feature_flag_called'",
            ),
        ]
    )
    def test_query_comparing_an_event_name_from_events_with_flag_calls_raises_once_events_gets_no_flag_calls(
        self, _name: str, query: str
    ):
        self._create_event_name_sources()

        with self.assertRaisesRegex(
            QueryError,
            re.escape(
                "because it compares an event name from the events table with $feature_flag_called in a way that can "
                "select those events"
            ),
        ):
            self._query_events(query, modifiers=HogQLQueryModifiers(useMaterializedViews=True))

    @parameterized.expand(
        [
            ("exclusion_in_a_view", "SELECT count() FROM event_rows WHERE event != '$feature_flag_called'", 1),
            (
                "names_from_both_tables_under_an_alias",
                f"SELECT count(kind) FROM (SELECT name AS kind FROM {NAMES_FROM_BOTH_TABLES})",
                3,
            ),
            (
                "names_from_both_tables_filtered",
                f"SELECT count() FROM {NAMES_FROM_BOTH_TABLES} WHERE name = '$pageview'",
                1,
            ),
            ("negated_comparison", "SELECT count() FROM event_rows WHERE NOT (event = '$feature_flag_called')", 1),
            (
                "exclusion_in_an_aggregate_condition",
                f"SELECT countIf(related.name NOT IN ('$feature_flag_called')) {PAGEVIEWS}",
                1,
            ),
            (
                "exclusion_over_a_subquery",
                "SELECT countIf(event != '$feature_flag_called') FROM (SELECT event FROM events)",
                1,
            ),
            (
                "subquery_of_other_events",
                "SELECT count() FROM (SELECT event FROM events WHERE event = '$pageview') "
                "WHERE event = '$feature_flag_called'",
                0,
            ),
            (
                "subquery_without_flag_calls",
                "SELECT count() FROM (SELECT event FROM events WHERE event != '$feature_flag_called') "
                "WHERE event = '$feature_flag_called'",
                0,
            ),
            (
                "exclusion_in_an_on_clause",
                "SELECT count() FROM events AS a JOIN events AS b "
                "ON a.uuid = b.uuid AND b.related.name != '$feature_flag_called' WHERE a.event = '$pageview'",
                1,
            ),
            (
                "label_compared_with_another_column",
                "SELECT count() FROM labels WHERE label IN (SELECT distinct_id FROM event_rows)",
                0,
            ),
            ("named_exclusion_in_a_filter", f"SELECT count() FROM {KEPT_EXCLUSION} WHERE kept", 1),
            ("named_exclusion_in_an_aggregate_condition", f"SELECT countIf(kept) FROM {KEPT_EXCLUSION}", 1),
            (
                "named_exclusion_through_max_and_an_or",
                f"SELECT countIf(kept OR distinct_id = '') FROM (SELECT distinct_id, max(kept) AS kept "
                f"FROM {KEPT_EXCLUSION} GROUP BY distinct_id)",
                1,
            ),
            ("constant_label_in_a_view", "SELECT count() FROM labels WHERE label = '$feature_flag_called'", 1),
            ("constant_label_in_a_join", f"SELECT countIf(labeled.label = '$feature_flag_called') {PAGEVIEWS}", 1),
            (
                "view_on_mode_0",
                EVENT_ROWS_FLAG_CALLS,
                1,
                FlagEvaluationsMode.EVENTS,
            ),
            (
                "view_on_mode_1",
                EVENT_ROWS_FLAG_CALLS,
                1,
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
            ),
            (
                "view_on_mode_1_with_the_union",
                EVENT_ROWS_FLAG_CALLS,
                1,
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                True,
            ),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_query_reading_event_names_from_events_runs_when_it_cannot_select_flag_calls_from_events(
        self,
        _name: str,
        query: str,
        expected: int,
        mode: FlagEvaluationsMode = FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
        union: bool | None = None,
    ):
        self._create_event_name_sources()

        assert self._query_events(query, mode=mode, union=union).results == [(expected,)]

    def _compile_with_materialized_views(self, query: str) -> HogQLQueryExecutor:
        self._create_event_name_sources()
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization,
            defaults={"flag_evaluations_mode": FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY},
        )
        # The local ClickHouse cannot read the S3 table, so the query is compiled without running it.
        executor = HogQLQueryExecutor(
            query=query, team=self.team, modifiers=HogQLQueryModifiers(useMaterializedViews=True)
        )
        executor.generate_clickhouse_sql()
        return executor

    @parameterized.expand(
        [
            ("constant_label", "materialized_labels", "WHERE label = '$feature_flag_called'"),
            ("exclusion", "materialized_kept_flags", "WHERE kept"),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_materialized_view_that_cannot_select_flag_calls_compiles_and_counts_only_itself_as_read(
        self, _name: str, view_name: str, filter: str
    ):
        executor = self._compile_with_materialized_views(f"SELECT count() FROM {view_name} {filter}")

        view = DataWarehouseSavedQuery.objects.get(team=self.team, name=view_name)
        assert executor.context.directly_read_ids == {str(view.id)}

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_read_of_a_materialized_view_whose_saved_query_cannot_read_flag_calls_raises(self):
        with self.assertRaisesRegex(
            QueryError, "it reads the materialized view materialized_call_rows_table, whose saved query can't read them"
        ):
            self._compile_with_materialized_views("SELECT distinct_id FROM materialized_call_rows")

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_materialized_view_whose_compile_fails_unexpectedly_counts_as_an_event_name(self):
        with (
            patch(f"{COMPILED_QUERY_CHECK}._compile_view", side_effect=RuntimeError("compile failed")),
            patch(f"{COMPILED_QUERY_CHECK}.capture_exception") as capture,
            self.assertRaisesRegex(QueryError, "compares an event name from the events table"),
        ):
            self._compile_with_materialized_views(
                "SELECT count() FROM materialized_labels WHERE label = '$feature_flag_called'"
            )
        capture.assert_called_once()

    @parameterized.expand(
        [
            ("no_lower_bound", "SELECT distinct_id FROM events WHERE event = '$feature_flag_called'"),
            (
                "bound_before_coverage",
                "SELECT distinct_id FROM events WHERE event = '$feature_flag_called' "
                "AND properties.$feature_flag = 'probe-flag' AND timestamp >= now() - INTERVAL 180 DAY",
            ),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_query_reads_flag_evaluations_without_coverage_once_events_gets_no_flag_calls(self, _name: str, query: str):
        self._create_events_only_flag_call()

        on_events = self._query_events(query, mode=FlagEvaluationsMode.READ_FLAG_EVALUATIONS).results
        on_flag_evaluations = self._query_events(query).results

        assert [row[0] for row in on_events] == ["events-distinct-id"]
        assert [row[0] for row in on_flag_evaluations] == ["probe-distinct-id"]

    def _create_events_only_flag_call(self, **properties: str) -> None:
        _create_event(
            team=self.team,
            event="$feature_flag_called",
            distinct_id="events-distinct-id",
            timestamp=self.occurred_at,
            properties={"$feature_flag": "probe-flag", "$window_id": "probe-window", **properties},
        )
        create_person(team=self.team, distinct_ids=["events-distinct-id"])
        flush_persons_and_events()

    def _create_view(self, name: str, query: str, columns: tuple[str, ...] = ("distinct_id",)) -> None:
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=name,
            query={"kind": "HogQLQuery", "query": query},
            columns=dict.fromkeys(columns, "String"),
        )

    @parameterized.expand(
        [
            (
                "mode_1_inside_coverage",
                {"calls": f"SELECT distinct_id FROM events WHERE {FLAG_CALL_CONJUNCTS}"},
                "SELECT distinct_id FROM calls",
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                ["probe-distinct-id"],
            ),
            (
                "mode_1_without_coverage",
                {"calls": "SELECT distinct_id FROM events WHERE event = '$feature_flag_called'"},
                "SELECT distinct_id FROM calls",
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                ["events-distinct-id"],
            ),
            (
                "mode_1_swapped_body_fails_to_resolve",
                {
                    "calls": "SELECT distinct_id, goe_0.properties AS group_properties FROM events "
                    f"WHERE {FLAG_CALL_CONJUNCTS}"
                },
                "SELECT distinct_id FROM calls",
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                ["events-distinct-id"],
            ),
            (
                "mode_2_without_coverage",
                {"calls": "SELECT distinct_id FROM events WHERE event = '$feature_flag_called'"},
                "SELECT distinct_id FROM calls",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ["probe-distinct-id"],
            ),
            (
                "mode_2_posthog_events",
                {"calls": "SELECT distinct_id FROM posthog.events WHERE event = '$feature_flag_called'"},
                "SELECT distinct_id FROM calls",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ["probe-distinct-id"],
            ),
            (
                "mode_2_view_of_a_view",
                {
                    "calls": "SELECT distinct_id FROM events WHERE event = '$feature_flag_called'",
                    "calls_of_calls": "SELECT distinct_id FROM calls",
                },
                "SELECT distinct_id FROM calls_of_calls",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ["probe-distinct-id"],
            ),
            (
                "mode_2_union_body",
                {
                    "calls": "SELECT distinct_id FROM events WHERE event = '$feature_flag_called' "
                    "UNION ALL SELECT 'other-distinct-id'"
                },
                "SELECT distinct_id FROM calls ORDER BY distinct_id",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ["other-distinct-id", "probe-distinct-id"],
            ),
            (
                "mode_2_events_after_another_table",
                {
                    "calls": f"SELECT e.distinct_id FROM {PROBE_DISTINCT_IDS} JOIN events AS e ON e.distinct_id = d.id "
                    "WHERE e.event = '$feature_flag_called'"
                },
                "SELECT distinct_id FROM calls",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ["probe-distinct-id"],
            ),
            (
                "mode_2_flag_calls_and_other_events",
                {
                    "calls": "SELECT distinct_id FROM events WHERE event IN ('$feature_flag_called', '$pageview') "
                    "AND timestamp >= now() - INTERVAL 7 DAY"
                },
                "SELECT distinct_id FROM calls",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ["probe-distinct-id"],
            ),
            (
                "mode_2_body_with_a_cte_named_events",
                {
                    "calls": "WITH events AS (SELECT distinct_id, event FROM posthog.flag_evaluations) "
                    "SELECT distinct_id FROM events WHERE event = '$feature_flag_called'"
                },
                "SELECT distinct_id FROM calls",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ["probe-distinct-id"],
            ),
            (
                "mode_2_persons_join_filter_over_a_persons_column",
                {
                    "calls": "SELECT e.distinct_id FROM events AS e JOIN persons AS p ON e.person_id = p.id "
                    "AND p.id IN JSONExtract(properties, 'allowed_ids', 'Array(UUID)') "
                    "WHERE e.event = '$feature_flag_called' AND e.timestamp >= now() - INTERVAL 7 DAY"
                },
                "SELECT distinct_id FROM calls",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                [],
            ),
            (
                "mode_2_flag_calls_and_other_events_under_an_enclosing_cte_named_posthog_events",
                {
                    "calls": "SELECT distinct_id FROM events WHERE event IN ('$feature_flag_called', '$pageview') "
                    "AND timestamp >= now() - INTERVAL 7 DAY"
                },
                "WITH `posthog.events` AS (SELECT 1 AS x) SELECT distinct_id FROM calls",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ["probe-distinct-id"],
            ),
            (
                "mode_2_under_an_enclosing_cte_named_events",
                {"calls": "SELECT distinct_id FROM events WHERE event = '$feature_flag_called'"},
                "WITH events AS (SELECT distinct_id, event FROM posthog.flag_evaluations) SELECT distinct_id FROM calls",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ["probe-distinct-id"],
            ),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_view_reads_its_flag_calls_as_a_query_of_its_own_would(
        self, _name: str, views: dict[str, str], query: str, mode: FlagEvaluationsMode, expected: list[str]
    ):
        self._create_events_only_flag_call()
        for name, body in views.items():
            self._create_view(name, body)

        assert [row[0] for row in self._query_events(query, mode=mode).results] == expected

    def test_view_joined_through_a_warehouse_join_reads_its_flag_calls_from_flag_evaluations(self):
        self._create_events_only_flag_call()
        _create_event(team=self.team, event="$pageview", distinct_id="probe-distinct-id", timestamp=self.occurred_at)
        flush_persons_and_events()
        self._create_view("calls", "SELECT distinct_id FROM events WHERE event = '$feature_flag_called'")
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="distinct_id",
            joining_table_name="calls",
            joining_table_key="distinct_id",
            field_name="calls",
        )

        results = self._query_events("SELECT calls.distinct_id FROM events WHERE event = '$pageview'").results

        assert [row[0] for row in results] == ["probe-distinct-id"]

    @parameterized.expand(
        [
            ("select_star", "SELECT * FROM events WHERE event = '$feature_flag_called'", "it selects \\* or COLUMNS"),
            (
                "select_star_matching_an_action",
                "SELECT * FROM events WHERE matchesAction({flag})",
                "it selects \\* or COLUMNS",
            ),
            (
                "event_time_group_properties",
                f"SELECT distinct_id, goe_0.properties FROM events WHERE {FLAG_CALL_CONJUNCTS}",
                "it reads something that table doesn't have",
            ),
        ]
    )
    def test_view_flag_evaluations_cannot_answer_raises_an_error_that_names_the_view(
        self, _name: str, body: str, reason: str
    ):
        action = create_action(team=self.team, steps_json=[{"event": "$feature_flag_called"}])
        self._create_view("calls", body.format(flag=action.id))

        with self.assertRaisesRegex(QueryError, f"the view calls can't read them there because {reason}"):
            self._query_events("SELECT distinct_id FROM calls")

    @parameterized.expand(
        [
            (
                "by_id",
                "SELECT distinct_id FROM events WHERE matchesAction({flag})",
                "SELECT distinct_id FROM calls",
                ["probe-distinct-id"],
            ),
            (
                "by_name",
                "SELECT distinct_id FROM events WHERE matchesAction('probe flag')",
                "SELECT distinct_id FROM calls",
                ["probe-distinct-id"],
            ),
            (
                "flag_calls_and_pageviews",
                "SELECT distinct_id FROM events WHERE matchesAction({mixed}) AND timestamp >= now() - INTERVAL 7 DAY",
                "SELECT distinct_id FROM calls ORDER BY distinct_id",
                ["pageview-distinct-id", "probe-distinct-id"],
            ),
            (
                "under_an_enclosing_cte_named_posthog_events",
                "SELECT distinct_id FROM events WHERE matchesAction({flag})",
                "WITH `posthog.events` AS (SELECT 1 AS x) SELECT distinct_id FROM calls",
                ["probe-distinct-id"],
            ),
            (
                "joined_into_a_query",
                "SELECT distinct_id FROM events WHERE matchesAction({flag})",
                f"SELECT c.distinct_id FROM {PROBE_DISTINCT_IDS} JOIN calls AS c ON c.distinct_id = d.id",
                ["probe-distinct-id"],
            ),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_view_that_matches_a_flag_call_action_reads_flag_evaluations(
        self, _name: str, body: str, query: str, expected: list[str]
    ):
        self._create_events_only_flag_call()
        _create_event(team=self.team, event="$pageview", distinct_id="pageview-distinct-id", timestamp=self.occurred_at)
        flush_persons_and_events()
        keyed_flag_step: dict[str, object] = {
            "event": "$feature_flag_called",
            "properties": [{"key": "$feature_flag", "value": "probe-flag", "type": "event", "operator": "exact"}],
        }
        flag_step: dict[str, object] = {"event": "$feature_flag_called"}
        create_action(team=self.team, name="probe flag", steps_json=[keyed_flag_step])
        actions = {
            "flag": create_action(team=self.team, steps_json=[flag_step]).id,
            "mixed": create_action(team=self.team, steps_json=[flag_step, {"event": "$pageview"}]).id,
        }
        self._create_view("calls", body.format(**actions))

        assert [row[0] for row in self._query_events(query).results] == expected

    @parameterized.expand(
        [
            ("events", "SELECT distinct_id FROM events WHERE matchesAction({action})"),
            ("posthog_events", "SELECT distinct_id FROM posthog.events WHERE matchesAction({action})"),
            (
                "events_after_persons",
                "SELECT e.distinct_id FROM persons AS p JOIN events AS e ON e.person_id = p.id "
                "WHERE matchesAction({action})",
            ),
        ]
    )
    def test_view_that_matches_an_action_without_flag_calls_is_unchanged_once_events_gets_no_flag_calls(
        self, _name: str, body: str
    ):
        action = create_action(team=self.team, steps_json=[{"event": "$pageview", "url": "example.com"}])
        self._create_view("pageviews", body.format(action=action.id))
        query = "SELECT distinct_id FROM pageviews"

        assert self._query_events(query).clickhouse == self._query_events(query, rewrite=False).clickhouse

    def test_view_reading_posthog_events_under_an_enclosing_cte_named_events_raises(self):
        self._create_view("calls", "SELECT distinct_id FROM posthog.events WHERE event = '$feature_flag_called'")

        with self.assertRaisesRegex(QueryError, "it reads the saved view calls, which reads them from events"):
            self._query_events("WITH events AS (SELECT 1 AS x) SELECT distinct_id FROM calls")

    def test_view_under_an_enclosing_cte_named_posthog_events_matches_its_action_on_the_events_table(self):
        for distinct_id, url in (
            ("shadow-distinct-id", "https://other.example.com"),
            ("probe-distinct-id", "https://example.com"),
        ):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=distinct_id,
                timestamp=self.occurred_at,
                properties={"$current_url": url},
            )
        flush_persons_and_events()
        action = create_action(
            team=self.team, steps_json=[{"event": "$pageview", "url": "https://example.com", "url_matching": "exact"}]
        )
        self._create_view(
            "pageviews",
            "SELECT e.distinct_id FROM posthog.events AS shadow CROSS JOIN events AS e "
            f"WHERE matchesAction({action.id}) AND e.event != '$feature_flag_called'",
        )
        query = (
            "WITH `posthog.events` AS (SELECT properties FROM events WHERE distinct_id = 'shadow-distinct-id') "
            "SELECT distinct_id FROM pageviews"
        )

        results = self._query_events(query, mode=FlagEvaluationsMode.READ_FLAG_EVALUATIONS).results

        assert [row[0] for row in results] == ["probe-distinct-id"]

    def test_view_read_under_a_cte_with_the_same_name_and_another_body_decides_its_swap_again(self):
        self._create_view(
            "calls",
            "SELECT distinct_id, flag_key AS fk FROM events WHERE event = '$feature_flag_called'",
            ("distinct_id", "fk"),
        )
        # The first branch's CTE reads flag_evaluations, so the swap keeps the binding of flag_key. The second
        # branch's CTE is a constant, so the swap there would read the flag_key column instead.
        query = (
            "WITH (SELECT flag_key FROM posthog.flag_evaluations LIMIT 1) AS flag_key SELECT fk FROM calls "
            "UNION ALL WITH 'sentinel' AS flag_key SELECT fk FROM calls"
        )

        with self.assertRaisesRegex(QueryError, "the view calls can't read them there because a name in it"):
            self._query_events(query)

    def test_chain_of_flag_call_views_runs_the_swap_once_per_view(self):
        self._create_events_only_flag_call()
        self._create_view(
            "calls_0",
            "SELECT distinct_id, event FROM events WHERE event = '$feature_flag_called'",
            ("distinct_id", "event"),
        )
        for level in range(1, 4):
            self._create_view(
                f"calls_{level}",
                # The resolver builds a new node for a body's CTE on each visit of that body.
                f"WITH one AS (SELECT 1 AS one) "
                f"SELECT distinct_id, event FROM calls_{level - 1} WHERE event = '$feature_flag_called'",
                ("distinct_id", "event"),
            )

        with patch(
            "posthog.hogql.resolver.swap_flag_calls",
            wraps=swap_flag_calls,
        ) as swap:
            results = self._query_events("SELECT distinct_id FROM calls_3").results

        assert [row[0] for row in results] == ["probe-distinct-id"]
        # Each extra resolve of a view body would otherwise rerun the swap on every view below it.
        assert sorted(call.kwargs["scope"].subject for call in swap.call_args_list) == [
            f"the view calls_{level}" for level in range(4)
        ]

    @parameterized.expand(
        [
            ("direct", {"calls_a": "calls_a"}),
            ("indirect", {"calls_a": "calls_b", "calls_b": "calls_a"}),
        ]
    )
    def test_flag_call_views_that_read_themselves_raise_a_cycle_error(self, _name: str, reads: dict[str, str]):
        for name, other in reads.items():
            self._create_view(
                name,
                f"SELECT distinct_id FROM events WHERE {FLAG_CALL_CONJUNCTS} UNION ALL SELECT distinct_id FROM {other}",
            )
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization,
            defaults={"flag_evaluations_mode": FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY},
        )

        # `execute_hogql_query` resolves for HogQL first, and that resolve raises before any swap runs. A ClickHouse
        # compile on its own reaches the swap. The low expansion limit makes a regression that recurses through the
        # swap fail with the wrong error within seconds.
        with (
            patch(
                "posthog.hogql.database.database.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: key == "hogql-flag-calls-from-flag-evaluations",
            ),
            patch("posthog.hogql.compilation.MAX_VIEW_EXPANSIONS", 20),
            self.assertRaisesRegex(QueryError, "Circular dependency detected in view 'calls_a'"),
        ):
            prepare_and_print_ast(
                parse_select("SELECT distinct_id FROM calls_a"),
                HogQLContext(team_id=self.team.pk, enable_select_queries=True),
                "clickhouse",
            )

    @parameterized.expand(
        [
            ("mode_1", FlagEvaluationsMode.READ_FLAG_EVALUATIONS),
            ("mode_2", FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY),
        ]
    )
    def test_flag_call_views_load_each_property_definition_once_per_query(self, _name: str, mode: FlagEvaluationsMode):
        for name in ("calls_a", "calls_b"):
            self._create_view(
                name,
                f"SELECT distinct_id, properties.$browser AS browser FROM events WHERE {FLAG_CALL_CONJUNCTS}",
                ("distinct_id", "browser"),
            )

        with patch(
            "posthog.hogql.transforms.flag_calls_from_flag_evaluations.load_property_metadata",
            wraps=load_property_metadata,
        ) as lookup:
            results = self._query_events(
                "SELECT distinct_id FROM calls_a UNION ALL SELECT distinct_id FROM calls_b", mode=mode
            )

        assert [row[0] for row in results.results] == ["probe-distinct-id", "probe-distinct-id"]
        loaded = Counter(name for call in lookup.call_args_list for name in call.kwargs["event_property_names"])
        assert loaded and max(loaded.values()) == 1

    @parameterized.expand(
        [
            ("string", "variant-a"),
            ("escaped_characters", 'say "hi" \\ bye'),
            ("number_as_string", "100"),
            ("number", 100),
            ("boolean", True),
            (
                "quoted_flag_key_read_through_json_extract_string",
                "variant-a",
                'say "hi"',
                "JSONExtractString(properties, '$feature_flag')",
            ),
        ]
    )
    def test_swapped_query_returns_what_events_returns_for_the_same_flag_calls(
        self,
        _name: str,
        response: str | int,
        flag_key: str = "parity-flag",
        flag_key_read: str = "properties.$feature_flag",
    ):
        # Mode 1 writes each flag call to both tables, so the two reads must agree row for row.
        row_uuid = uuid.uuid4()
        properties: dict[str, str | int | None] = {"$feature_flag": flag_key, "$feature_flag_response": response}
        self._insert_row(row_uuid, properties)
        _create_event(
            team=self.team,
            event="$feature_flag_called",
            distinct_id="probe-distinct-id",
            timestamp=self.occurred_at,
            properties=properties,
            event_uuid=str(row_uuid),
            person_id=self.person_id,
        )
        # The override is a merge after the call, so each table must correct the person it stored.
        merged_person_id = uuid.uuid4()
        self._override(merged_person_id, version=1)
        flush_persons_and_events()
        query = (
            "SELECT uuid, distinct_id, person_id, properties.$feature_flag_response FROM events "
            f"WHERE event = '$feature_flag_called' AND {flag_key_read} = '{flag_key}' "
            "AND timestamp >= now() - INTERVAL 7 DAY"
        )
        modifiers = HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS)

        from_events = self._query_events(query, rewrite=False, modifiers=modifiers).results
        swapped = self._query_events(query, modifiers=modifiers)

        assert len(from_events) == 1
        assert from_events[0][2] == merged_person_id
        assert swapped.clickhouse is not None
        assert "FROM flag_evaluations" in swapped.clickhouse
        if (
            settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            and isinstance(response, str)
            and not is_json_verbatim(response)
        ):
            # The native-JSON events table decodes JSON escapes in a property value. flag_evaluations returns the
            # escaped text, as the legacy events table does.
            assert [row[:3] for row in swapped.results] == [row[:3] for row in from_events]
            assert from_events[0][3] == response
            assert swapped.results[0][3] == json.dumps(response)[1:-1]
            return
        assert swapped.results == from_events

    def test_group_key_of_a_call_from_before_its_group_type_existed_reads_as_on_events(self):
        create_group_type_mapping(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        _create_event(
            team=self.team,
            event="$feature_flag_called",
            distinct_id="probe-distinct-id",
            timestamp=self.occurred_at,
            properties={"$feature_flag": "probe-flag", "$group_0": "acme"},
            event_uuid=str(self.row_uuid),
        )
        flush_persons_and_events()
        query = f"SELECT `$group_0`, goe_0.key FROM events WHERE {FLAG_CALL_CONJUNCTS}"

        from_events = self._query_events(query, rewrite=False).results

        assert from_events == [("", "acme")]
        assert self._query_events(query).results == from_events

    def test_swapped_prewhere_that_reads_an_overridden_person_id_runs(self):
        response = self._query_events(
            f"SELECT count() FROM events PREWHERE person_id IS NOT NULL WHERE {FLAG_CALL_CONJUNCTS}",
            modifiers=HogQLQueryModifiers(
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
            ),
        )

        assert response.results == [(1,)]

    def test_swapped_scan_reads_exception_values_as_an_array(self):
        results = self._query_events(
            f"SELECT count() FROM events WHERE {FLAG_CALL_CONJUNCTS} AND NOT has(properties.$exception_values, 'x')"
        ).results

        assert results == [(1,)]

    @parameterized.expand(
        [
            # The events-only call has the JSON value true as its key. A typed comparison matches it on events.
            ("mode_1", FlagEvaluationsMode.READ_FLAG_EVALUATIONS, True),
            ("mode_2", FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY, False),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_flag_key_typed_as_boolean_selects_the_same_calls_with_and_without_the_rewrite(
        self, _name: str, mode: FlagEvaluationsMode, with_events_only_call: bool
    ):
        PropertyDefinition.objects.create(
            team=self.team, name="$feature_flag", property_type="Boolean", type=PropertyDefinition.Type.EVENT
        )
        row_uuid = uuid.uuid4()
        self._insert_row(row_uuid, {"$feature_flag": "true"})
        _create_event(
            team=self.team,
            event="$feature_flag_called",
            distinct_id="probe-distinct-id",
            timestamp=self.occurred_at,
            properties={"$feature_flag": "true"},
            event_uuid=str(row_uuid),
        )
        if with_events_only_call:
            _create_event(
                team=self.team,
                event="$feature_flag_called",
                distinct_id="events-distinct-id",
                timestamp=self.occurred_at,
                properties={"$feature_flag": True},
            )
        flush_persons_and_events()
        query = (
            "SELECT distinct_id FROM events WHERE event = '$feature_flag_called' "
            "AND properties.$feature_flag = 'TRUE' AND timestamp >= now() - INTERVAL 7 DAY"
        )

        from_events = self._query_events(query, rewrite=False).results

        swapped = self._query_events(query, mode=mode)

        assert len(from_events) == (2 if with_events_only_call else 1)
        assert sorted(swapped.results) == sorted(from_events)
        if mode == FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY:
            assert swapped.clickhouse is not None
            assert "FROM flag_evaluations" in swapped.clickhouse

    @parameterized.expand(
        [
            # The legacy events table returns the escaped text, as flag_evaluations does, so neither read matches.
            ("legacy_events", False, 0, 0),
            # The native JSON events table decodes the escapes. In production it holds no flag calls, so the rewrite
            # reads flag_evaluations, whose escaped text the filter does not match.
            ("native_json_events", True, 1, 0),
        ]
    )
    def test_filter_on_an_escaped_property_with_and_without_the_rewrite(
        self, _name: str, use_new_events_schema: bool, events_count: int, rewritten_count: int
    ):
        row_uuid = uuid.uuid4()
        properties: dict[str, str | int | None] = {"$feature_flag": "probe-flag", "message": 'say "hi"'}
        self._insert_row(row_uuid, properties)
        query = f"SELECT count() FROM events WHERE {FLAG_CALL_CONJUNCTS} AND properties.message = 'say \"hi\"'"

        with override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=use_new_events_schema):
            _create_event(
                team=self.team,
                event="$feature_flag_called",
                distinct_id="probe-distinct-id",
                timestamp=self.occurred_at,
                properties=properties,
                event_uuid=str(row_uuid),
            )
            flush_persons_and_events()
            from_events = self._query_events(query, rewrite=False)
            rewritten = self._query_events(query, mode=FlagEvaluationsMode.READ_FLAG_EVALUATIONS)

        assert from_events.results == [(events_count,)]
        assert rewritten.results == [(rewritten_count,)]
        assert rewritten.clickhouse is not None
        assert "FROM flag_evaluations" in rewritten.clickhouse

    @parameterized.expand(
        [
            ("no_materialized_column", None, "isNull(properties.$current_url)", True),
            ("materialized_event_property", ("properties", "$current_url"), "isNull(properties.$current_url)", False),
            ("materialized_person_property", ("person_properties", "email"), "isNull(person.properties.email)", False),
            # The pin keeps the flag key away from "" and "null", the values a materialized column reads differently.
            ("materialized_flag_key", ("properties", "$feature_flag"), "isNull(properties.$current_url)", True),
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_property_read_from_a_materialized_column_on_events_keeps_reading_events_in_mode_1(
        self, _name: str, materialized_property: tuple[TableColumn, str] | None, condition: str, swaps: bool
    ):
        if materialized_property is not None:
            table_column, property_name = materialized_property
            materialize("events", property_name, table_column=table_column)
            self.addCleanup(cleanup_materialized_columns)
        for value in ("", "null"):
            row_uuid = uuid.uuid4()
            properties: dict[str, str | int | None] = {"$feature_flag": "parity-flag", "$current_url": value}
            self._insert_row(row_uuid, properties, person_properties={"email": value})
            _create_event(
                team=self.team,
                event="$feature_flag_called",
                distinct_id="probe-distinct-id",
                timestamp=self.occurred_at,
                properties=properties,
                person_properties={"email": value},
                person_id=self.person_id,
                event_uuid=str(row_uuid),
            )
        flush_persons_and_events()
        query = (
            "SELECT count() FROM events WHERE event = '$feature_flag_called' "
            f"AND properties.$feature_flag = 'parity-flag' AND timestamp >= now() - INTERVAL 7 DAY AND {condition}"
        )
        modifiers = HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS)
        mode = FlagEvaluationsMode.READ_FLAG_EVALUATIONS

        from_events = self._query_events(query, rewrite=False, modifiers=modifiers)
        rewritten = self._query_events(query, modifiers=modifiers, mode=mode)

        assert rewritten.results == from_events.results
        assert rewritten.clickhouse is not None
        assert ("FROM flag_evaluations" in rewritten.clickhouse) is swaps

    def test_flag_call_query_on_events_prints_a_read_of_flag_evaluations(self):
        # The printed coverage floor is a date, so the snapshot needs a fixed clock.
        with time_machine.travel(datetime(2026, 11, 24, 12, tzinfo=UTC), tick=False):
            printed = self._query_events(FLAG_CALLS_ON_EVENTS).clickhouse
        self.assertQueryMatchesSnapshot(printed)

    def _create_lazy_join_sources(self) -> None:
        # Each join can reach both calls. Only the events-only call is in events, and only the setUp row is in
        # flag_evaluations, so a result tells which table the join read.
        self._create_events_only_flag_call(**{"$session_id": SESSION_ID})
        produce_replay_summary(
            team_id=self.team.pk,
            session_id=SESSION_ID,
            distinct_id="probe-distinct-id",
            first_timestamp=self.occurred_at,
        )
        for distinct_id in ("probe-distinct-id", "events-distinct-id"):
            create_person(team=self.team, distinct_ids=[f"login-{distinct_id}"], properties={"login": distinct_id})
        self._join_persons_to_events("calls")
        self._join_persons_to_events(
            "exposures", configuration={"experiments_optimized": True, "experiments_timestamp_key": "created_at"}
        )
        flush_persons_and_events()

    def _join_persons_to_events(
        self,
        field_name: str,
        source_table_key: str = "properties.login",
        joining_table_key: str = "distinct_id",
        configuration: dict | None = None,
    ) -> None:
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key=source_table_key,
            joining_table_name="events",
            joining_table_key=joining_table_key,
            field_name=field_name,
            configuration=configuration or {},
        )

    def _database_with_join_type(self, join_type: str) -> Database:
        # Saved warehouse joins can't set a join type, so the join is added to the catalog as the join validator adds it.
        database = Database.create_for(team=self.team)
        database.get_table("persons").fields["calls"] = LazyJoin(
            from_field=["properties", "login"],
            to_field=["distinct_id"],
            join_table=database.get_table("events"),
            resolver=DATA_WAREHOUSE,
            resolver_params=data_warehouse_resolver_params(
                source_table_key="properties.login",
                joining_table_key="distinct_id",
                joining_table_name="events",
                override_join_type=join_type,
            ),
        )
        return database

    @parameterized.expand(_with_union([("experiments",)]))
    def test_lazy_join_reads_flag_calls_from_flag_evaluations_once_events_gets_no_flag_calls(
        self, _name: str, union: bool
    ):
        self._create_lazy_join_sources()
        query = (
            "SELECT exposures.distinct_id, exposures.properties.$feature_flag_response FROM persons "
            f"WHERE {CREATED_AT_BOUNDS}"
        )

        on_events = self._query_events(query, rewrite=False, union=union)
        on_flag_evaluations = self._query_events(query, union=union)

        joined = [
            (response.clickhouse or "").split("ASOF LEFT JOIN")[-1] for response in (on_events, on_flag_evaluations)
        ]
        assert all("lessOrEquals(timestamp" in subquery for subquery in joined)
        assert "FROM flag_evaluations" in joined[1]
        assert [row for row in on_events.results if row[0]] == [("events-distinct-id", None)]
        assert [row for row in on_flag_evaluations.results if row[0]] == [("probe-distinct-id", "variant-x")]

    @parameterized.expand(
        [
            *_lazy_join_cases(
                [
                    (
                        "flag_calls_and_other_events",
                        "SELECT {j}.distinct_id FROM {source} WHERE {j}.event IN ('$pageview', '$feature_flag_called')",
                    ),
                    (
                        "or_with_another_event",
                        "SELECT {j}.distinct_id FROM {source} "
                        "WHERE {j}.event = '$feature_flag_called' OR {j}.event = '$pageview'",
                    ),
                    ("select_column", "SELECT countIf({j}.event = '$feature_flag_called') FROM {source}"),
                    (
                        "select_column_in_function_form",
                        "SELECT countIf(equals({j}.event, '$feature_flag_called')) FROM {source}",
                    ),
                    (
                        "on_clause_of_an_explicit_join",
                        "SELECT {j}.distinct_id FROM {source} JOIN (SELECT 'probe-distinct-id' AS id) AS d "
                        "ON {j}.distinct_id = d.id AND {j}.event = '$feature_flag_called'",
                    ),
                    (
                        "or_with_a_branch_that_does_not_pin",
                        "SELECT {j}.distinct_id FROM {source} "
                        "WHERE {j}.event = '$feature_flag_called' OR {j}.distinct_id = 'probe-distinct-id'",
                    ),
                    (
                        "pin_in_having",
                        "SELECT {j}.distinct_id FROM {source} GROUP BY {j}.distinct_id, {j}.event "
                        "HAVING {j}.event = '$feature_flag_called'",
                    ),
                    (
                        "not_of_not_equal",
                        "SELECT {j}.distinct_id FROM {source} WHERE NOT ({j}.event != '$feature_flag_called')",
                    ),
                    (
                        "not_of_not_equal_in_function_form",
                        "SELECT {j}.distinct_id FROM {source} WHERE not(notEquals({j}.event, '$feature_flag_called'))",
                    ),
                    (
                        "not_of_not_of_equal",
                        "SELECT {j}.distinct_id FROM {source} WHERE NOT (NOT ({j}.event = '$feature_flag_called'))",
                    ),
                    (
                        "not_of_and_of_not_equals",
                        "SELECT {j}.distinct_id FROM {source} "
                        "WHERE NOT ({j}.event != '$feature_flag_called' AND {j}.event != '$pageview')",
                    ),
                    (
                        "not_of_a_function_over_not_equal",
                        "SELECT {j}.distinct_id FROM {source} "
                        "WHERE NOT if({j}.distinct_id = '', 0, {j}.event != '$feature_flag_called')",
                    ),
                ]
            ),
            *[
                (
                    name,
                    "SELECT calls.distinct_id FROM persons WHERE calls.event = '$feature_flag_called'",
                    "persons.calls",
                    union,
                    re.escape(f"its join type, {join_type}, can't apply a filter on persons.calls.event"),
                    join_type,
                )
                for name, join_type, union in _with_union(
                    [("asof_left_join", "ASOF LEFT JOIN"), ("left_any_join", "LEFT ANY JOIN")]
                )
            ],
            *[
                (name, query, EXPERIMENTS_JOIN, union, "it reads something that table doesn't have")
                for name, query, union in _with_union(
                    [
                        (
                            "experiments_join_reading_event_time_group_properties",
                            f"SELECT exposures.goe_0.properties FROM persons WHERE {CREATED_AT_BOUNDS}",
                        )
                    ]
                )
            ],
        ]
    )
    def test_lazy_join_raises_when_flag_evaluations_cannot_answer(
        self,
        _name: str,
        query: str,
        join_name: str,
        union: bool,
        reason: str | None = None,
        join_type: str | None = None,
    ):
        self._create_lazy_join_sources()
        database = (lambda: self._database_with_join_type(join_type)) if join_type is not None else None

        with self.assertRaisesRegex(QueryError, _join_refusal(join_name, reason)):
            self._query_events(query, union=union, database=database)

    @parameterized.expand(
        _with_union(
            [
                (
                    "pin_in_on_clause",
                    "SELECT p.calls.distinct_id FROM persons a "
                    "JOIN persons p ON a.id = p.id AND p.calls.event = '$feature_flag_called'",
                ),
                (
                    "pin_in_where",
                    "SELECT p.calls.distinct_id FROM persons a "
                    "JOIN persons p ON a.id = p.id AND p.calls.distinct_id != '' "
                    "WHERE p.calls.event = '$feature_flag_called'",
                ),
                (
                    "another_lazy_join_in_on_clause",
                    "SELECT p.calls.distinct_id FROM persons a "
                    "JOIN persons p ON a.id = p.id AND p.pdi.distinct_id != '' "
                    "WHERE p.calls.event = '$feature_flag_called'",
                ),
            ]
        )
    )
    def test_lazy_join_raises_when_a_join_condition_reads_it(self, _name: str, query: str, union: bool):
        self._create_lazy_join_sources()

        with self.assertRaisesRegex(
            QueryError,
            _join_refusal(
                "p.calls", re.escape("a join condition reads a lazy join of the table that p.calls comes from")
            ),
        ):
            self._query_events(query, union=union)

    @parameterized.expand(
        [
            ("limit", lambda subquery: setattr(subquery, "limit", ast.Constant(value=10))),
            ("group_by", lambda subquery: setattr(subquery, "group_by", [ast.Field(chain=["distinct_id"])])),
            ("distinct", lambda subquery: setattr(subquery, "distinct", True)),
            ("aggregate", lambda subquery: subquery.select.append(ast.Call(name="count", args=[]))),
            (
                "window_function",
                lambda subquery: subquery.select.append(
                    ast.WindowFunction(
                        name="row_number",
                        over_expr=ast.WindowExpr(order_by=[ast.OrderExpr(expr=ast.Field(chain=["timestamp"]))]),
                    )
                ),
            ),
            ("qualify", lambda subquery: setattr(subquery, "qualify", ast.Constant(value=True))),
        ]
    )
    def test_lazy_join_raises_when_its_subquery_does_not_pass_rows_through(
        self, _name: str, change_subquery: Callable[[ast.SelectQuery], None]
    ):
        self._create_lazy_join_sources()

        def changed_join(join_to_add, context, node):
            join = resolve_data_warehouse_join(join_to_add, context, node)
            assert isinstance(join.table, ast.SelectQuery)
            change_subquery(join.table)
            return join

        with (
            patch.dict(RESOLVERS, {DATA_WAREHOUSE: changed_join}),
            self.assertRaisesRegex(QueryError, _join_refusal("persons.calls", "the subquery of persons.calls groups")),
        ):
            self._query_events("SELECT calls.distinct_id FROM persons WHERE calls.event = '$feature_flag_called'")

    @parameterized.expand(
        _with_union(
            [
                *[
                    (f"{shape}_{join}", template.format(j=field, source=source), mode)
                    for join, source, field in LAZY_JOINS_TO_EVENTS
                    for shape, template, mode in (
                        (
                            "pin_on_mode_1",
                            "SELECT {j}.distinct_id FROM {source} WHERE {j}.event = '$feature_flag_called'",
                            FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                        ),
                        (
                            "pin_on_mode_0",
                            "SELECT {j}.distinct_id FROM {source} WHERE {j}.event = '$feature_flag_called'",
                            FlagEvaluationsMode.EVENTS,
                        ),
                        # The query contains '$feature_flag_called', so `swaps_flag_calls` accepts it. No condition
                        # compares the join's `event` with it, so the hook leaves the join reading events.
                        (
                            "flag_calls_named_but_not_compared_with_event",
                            "SELECT {j}.event FROM {source} WHERE {j}.properties.label = '$feature_flag_called'",
                            FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                        ),
                        (
                            "not_equal",
                            "SELECT {j}.distinct_id FROM {source} WHERE {j}.event != '$feature_flag_called'",
                            FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                        ),
                        (
                            "not_in",
                            "SELECT {j}.distinct_id FROM {source} WHERE {j}.event NOT IN ('$feature_flag_called')",
                            FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                        ),
                        (
                            "not_of_equal",
                            "SELECT {j}.distinct_id FROM {source} WHERE NOT ({j}.event = '$feature_flag_called')",
                            FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                        ),
                        (
                            "not_of_in",
                            "SELECT {j}.distinct_id FROM {source} WHERE NOT ({j}.event IN ('$feature_flag_called'))",
                            FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                        ),
                        (
                            "not_of_or_of_equals",
                            "SELECT {j}.distinct_id FROM {source} "
                            "WHERE NOT ({j}.event = '$feature_flag_called' OR {j}.event = '$pageview')",
                            FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                        ),
                    )
                ],
                (
                    "experiments_on_mode_1",
                    f"SELECT exposures.distinct_id FROM persons WHERE {CREATED_AT_BOUNDS}",
                    FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                ),
                (
                    "join_that_does_not_read_events",
                    "SELECT console_logs.level FROM session_replay_events "
                    "WHERE console_logs.message = '$feature_flag_called'",
                    FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ),
                (
                    "join_condition_reads_it_on_mode_1",
                    "SELECT p.calls.distinct_id FROM persons a "
                    "JOIN persons p ON a.id = p.id AND p.calls.event = '$feature_flag_called'",
                    FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                ),
                (
                    "join_condition_reads_it_without_flag_calls",
                    "SELECT p.calls.distinct_id FROM persons a "
                    "JOIN persons p ON a.id = p.id AND p.calls.distinct_id != ''",
                    FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                ),
            ]
        )
    )
    # The native JSON events table holds no flag calls, so it reads them as mode 2 does on every mode.
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_lazy_join_sql_matches_events_baseline(
        self, _name: str, query: str, mode: FlagEvaluationsMode, union: bool
    ):
        self._create_lazy_join_sources()

        # The replay join bounds its scan by a time it computes in Python, so both prints need the same clock.
        with time_machine.travel(datetime.now(UTC), tick=False):
            swapped = self._query_events(query, mode=mode, union=union).clickhouse
            baseline = self._query_events(query, rewrite=False, union=union).clickhouse

        assert swapped == baseline

    @parameterized.expand(
        _lazy_join_cases(
            [
                ("top_level_pin", "SELECT {j}.distinct_id FROM {source} WHERE {j}.event = '$feature_flag_called'"),
                (
                    "in_of_only_flag_calls",
                    "SELECT {j}.distinct_id FROM {source} WHERE {j}.event IN ('$feature_flag_called')",
                ),
                (
                    "or_whose_every_branch_pins",
                    "SELECT {j}.distinct_id FROM {source} "
                    "WHERE ({j}.event = '$feature_flag_called' AND {j}.distinct_id = 'probe-distinct-id') "
                    "OR ({j}.event = '$feature_flag_called' AND {j}.distinct_id = 'events-distinct-id')",
                ),
                (
                    "pin_through_a_select_alias",
                    "SELECT {j}.distinct_id, {j}.event AS e FROM {source} WHERE e = '$feature_flag_called'",
                ),
                (
                    "pin_next_to_another_filter",
                    "SELECT {j}.distinct_id FROM {source} "
                    "WHERE {j}.distinct_id != '' AND {j}.event = '$feature_flag_called'",
                ),
            ]
        )
    )
    def test_lazy_join_pushes_an_outer_pin_into_the_join(self, _name: str, query: str, _join_name: str, union: bool):
        self._create_lazy_join_sources()

        on_events = self._query_events(query, rewrite=False, union=union).results
        on_flag_evaluations = self._query_events(query, union=union).results

        assert [row[0] for row in on_events] == ["events-distinct-id"]
        assert [row[0] for row in on_flag_evaluations] == ["probe-distinct-id"]

    @parameterized.expand(
        _with_union(
            [
                (
                    "explicit_events_join",
                    "SELECT e.distinct_id, events.event FROM session_replay_events "
                    "JOIN events AS e ON e.$session_id = session_replay_events.session_id "
                    "WHERE e.event = '$feature_flag_called'",
                    # The replay join still reads every event of the session, including the replay helper's event.
                    ["$feature_flag_called", "foobarino"],
                ),
                (
                    "another_lazy_join_to_events",
                    "SELECT calls.distinct_id, other_calls.event FROM persons WHERE calls.event = '$feature_flag_called'",
                    ["foobarino"],
                ),
                (
                    "same_lazy_join_on_another_alias",
                    "SELECT a.calls.distinct_id, p.calls.event FROM persons a JOIN persons p ON a.id = p.id "
                    "WHERE a.calls.event = '$feature_flag_called'",
                    ["foobarino"],
                ),
            ]
        )
    )
    def test_lazy_join_pushes_no_pin_from_a_filter_on_another_tables_event(
        self, _name: str, query: str, events: list[str], union: bool
    ):
        self._create_lazy_join_sources()
        self._join_persons_to_events("other_calls")

        results = self._query_events(query, union=union).results

        assert sorted({row[1] for row in results}) == events

    @parameterized.expand(
        [
            (f"{value_name}_{join}", field, source, response, reads_as_null)
            for value_name, response, reads_as_null in (
                ("escaped_characters", 'say "hi" \\ bye', False),
                ("number_as_string", "100", False),
                ("empty_string", "", True),
                ("null_as_string", "null", True),
            )
            for join, source, field in LAZY_JOINS_TO_EVENTS
        ]
    )
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_lazy_join_pushes_a_pin_that_selects_what_events_selects(
        self, _name: str, field: str, source: str, response: str, reads_as_null: bool
    ):
        self._create_lazy_join_sources()
        row_uuid = uuid.uuid4()
        properties: dict[str, str | int | None] = {
            "$feature_flag": "parity-flag",
            "$feature_flag_response": response,
            "$session_id": SESSION_ID,
        }
        self._insert_row(row_uuid, properties)
        _create_event(
            team=self.team,
            event="$feature_flag_called",
            distinct_id="probe-distinct-id",
            timestamp=self.occurred_at,
            properties=properties,
            event_uuid=str(row_uuid),
        )
        flush_persons_and_events()
        query = (
            f"SELECT {field}.distinct_id, {field}.properties.$feature_flag_response FROM {source} "
            f"WHERE {field}.event = '$feature_flag_called' AND {field}.properties.$feature_flag = 'parity-flag'"
        )

        from_events = self._query_events(query, rewrite=False).results
        swapped = self._query_events(query)

        assert [row[0] for row in from_events] == ["probe-distinct-id"]
        assert swapped.clickhouse is not None
        assert "FROM flag_evaluations" in swapped.clickhouse
        # The test events table has no materialized column, so it returns the JSON text where production reads NULL.
        expected = [(distinct_id, None if reads_as_null else read) for distinct_id, read in from_events]
        assert swapped.results == expected

    @parameterized.expand(
        [
            ("properties_on_events", PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS),
            ("properties_joined", PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED),
            ("no_override", PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS),
            ("disabled", PersonsOnEventsMode.DISABLED),
        ]
    )
    def test_lazy_join_pushes_a_pin_through_a_person_id_key(
        self, _name: str, persons_on_events_mode: PersonsOnEventsMode
    ):
        self._create_lazy_join_sources()
        create_person(team=self.team, uuid=str(self.person_id), distinct_ids=["probe-distinct-id"])
        self._join_persons_to_events("calls_by_person", source_table_key="id", joining_table_key="person_id")
        flush_persons_and_events()
        query = "SELECT calls_by_person.distinct_id FROM persons WHERE calls_by_person.event = '$feature_flag_called'"

        modifiers = HogQLQueryModifiers(personsOnEventsMode=persons_on_events_mode)

        assert self._query_events(query, modifiers=modifiers).results == [("probe-distinct-id",)]
