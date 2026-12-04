import io
import re
import copy
import json
import time
import uuid
import pickle
import threading
import dataclasses
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial
from types import SimpleNamespace
from typing import Any, Literal, Optional, cast

import pytest
from posthog.test.base import BaseTest, FuzzyInt, NonAtomicBaseTest, QueryMatchingTest, snapshot_postgres_queries
from unittest import TestCase
from unittest.mock import Mock, patch

from django.conf import settings
from django.db import DatabaseError, connection, connections, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from cachetools import TTLCache
from parameterized import param, parameterized
from prometheus_client import REGISTRY
from pydantic import BaseModel

from posthog.schema import (
    DatabaseSchemaDataWarehouseTable,
    DatabaseSchemaPostHogTable,
    DataWarehouseEventsModifier,
    HogQLQueryModifiers,
    PersonsOnEventsMode,
)

from posthog.hogql import ast
from posthog.hogql.constants import MAX_SELECT_RETURNED_ROWS
from posthog.hogql.context import HogQLContext
from posthog.hogql.database import warehouse_rows_cache
from posthog.hogql.database.database import (
    _CATALOG_PICKLE_MODULE_PREFIXES,
    _CATALOG_PICKLE_MODULES,
    _TEAM_FLAG_CACHE,
    ROOT_TABLES__DO_NOT_ADD_ANY_MORE,
    Database,
    _cached_saved_expression,
    _cached_team_flag,
    _CatalogUnpickler,
    _compute_system_table_access_decision,
    _construct_database_root_node,
    _preload_active_external_data_schemas,
    build_database_root_node,
    get_data_warehouse_table_name,
)
from posthog.hogql.database.direct_mysql_table import DirectMySQLTable
from posthog.hogql.database.direct_postgres_table import DirectPostgresTable
from posthog.hogql.database.direct_redshift_table import DirectRedshiftTable
from posthog.hogql.database.direct_snowflake_table import DirectSnowflakeTable
from posthog.hogql.database.direct_sql_table import DirectSQLTable
from posthog.hogql.database.lazy_join_tags import FOREIGN_KEY
from posthog.hogql.database.models import (
    DANGEROUS_NoTeamIdCheckTable,
    DatabaseField,
    DateTimeDatabaseField,
    ExpressionField,
    FieldTraverser,
    LazyJoin,
    LazyTable,
    SavedQuery,
    StringDatabaseField,
    Table,
    TableNode,
)
from posthog.hogql.database.postgres_table import PostgresTable
from posthog.hogql.database.request_scope import SharedDatabases, sharing_databases
from posthog.hogql.database.s3_table import DataWarehouseTable as HogQLDataWarehouseTable
from posthog.hogql.database.schema.sessions_v2 import RawSessionsTableV2
from posthog.hogql.database.schema.sessions_v3 import SessionsTableV3
from posthog.hogql.database.schema.traffic_type import (
    create_is_bot_field,
    create_traffic_type_field,
    log_traffic_fields,
)
from posthog.hogql.database.sources_cache import (
    SOURCES_CACHE_MAX_ENTRY_WEIGHT,
    SOURCES_CACHE_TTL_SECONDS,
    SourcesCacheKey,
    clear_sources_cache,
    get_or_fetch_sources,
)
from posthog.hogql.database.utils import _cached_join_field_chain, get_join_field_chain
from posthog.hogql.database.warehouse_rows_cache import (
    WarehouseRows,
    WarehouseRowsCacheMode,
    clear_warehouse_rows_cache,
    first_difference,
    get_warehouse_rows,
)
from posthog.hogql.errors import ExposedHogQLError, QueryError, TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.resolver import resolve_types_from_table
from posthog.hogql.test.utils import pretty_print_in_tests
from posthog.hogql.timings import HogQLTimings

from posthog.constants import AvailableFeature
from posthog.models.group_type_mapping import get_group_types_for_project, invalidate_group_types_cache
from posthog.models.instance_setting import override_instance_config
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.scoping import team_scope
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.schema_enums import SessionTableVersion
from posthog.shared_link_user import SharedLinkUser
from posthog.synthetic_user import SyntheticUser
from posthog.test.test_utils import create_group_type_mapping_without_created_at

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.data_modeling.backend.facade.models import DataWarehouseManagedViewSet, DataWarehouseSavedQuery
from products.data_tools.backend.models.expression import DataWarehouseExpression
from products.data_tools.backend.models.join import DataWarehouseJoin
from products.event_definitions.backend.models import PropertyDefinition
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig
from products.revenue_analytics.backend.views import RevenueAnalyticsChargeView
from products.revenue_analytics.backend.views.core import SourceHandle
from products.revenue_analytics.backend.views.orchestrator import build_revenue_views_for_handles
from products.revenue_analytics.backend.views.test.data.structure import REVENUE_ANALYTICS_CONFIG_SAMPLE_EVENT
from products.warehouse_sources.backend.facade.contracts import RevenueSource
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataJob,
    ExternalDataSchema,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.types import DataWarehouseManagedViewSetKind, ExternalDataSourceType


def _collect_mutable_object_ids(obj: Any, ids: set[int]) -> None:
    # Record the id() of every mutable object in a catalog tree, so two trees can be checked for sharing.
    stack = [obj]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BaseModel):
            ids.add(id(current))
            stack.extend(current.__dict__.values())
        elif dataclasses.is_dataclass(current) and not isinstance(current, type):
            ids.add(id(current))
            stack.extend(getattr(current, f.name) for f in dataclasses.fields(current))
        elif isinstance(current, dict):
            ids.add(id(current))
            stack.extend(current.values())
        elif isinstance(current, (list, set)):
            ids.add(id(current))
            stack.extend(current)
        elif isinstance(current, (tuple, frozenset)):
            stack.extend(current)


class TestBuildDatabaseRootNode(TestCase):
    # The static catalog build touches no database, so these run on a plain TestCase (no Postgres).

    @parameterized.expand([("with_posthog_tables", True), ("without_posthog_tables", False)])
    def test_build_database_root_node_matches_fresh_construction(self, _name: str, include_posthog_tables: bool):
        cached = build_database_root_node(include_posthog_tables=include_posthog_tables)
        fresh = _construct_database_root_node(include_posthog_tables=include_posthog_tables)

        assert cached == fresh
        assert cached is not fresh
        if include_posthog_tables:
            assert "events" in cached.children

    @parameterized.expand([("with_posthog_tables", True), ("without_posthog_tables", False)])
    def test_build_database_root_node_catalog_stays_picklable(self, _name: str, include_posthog_tables: bool):
        # Guards against a future catalog field becoming unpicklable (which would otherwise fail at request time).
        fresh = _construct_database_root_node(include_posthog_tables=include_posthog_tables)
        restored = pickle.loads(pickle.dumps(fresh, protocol=pickle.HIGHEST_PROTOCOL))

        assert restored == fresh
        if include_posthog_tables:
            assert restored.children["events"].table is not fresh.children["events"].table

    def test_build_database_root_node_loads_are_deeply_independent(self):
        # Hold both trees while walking, or a GC'd first tree's id()s get recycled by the second (false overlap).
        first = build_database_root_node()
        second = build_database_root_node()
        first_ids: set[int] = set()
        second_ids: set[int] = set()
        _collect_mutable_object_ids(first, first_ids)
        _collect_mutable_object_ids(second, second_ids)

        assert first_ids and second_ids
        assert first_ids.isdisjoint(second_ids)

    def test_join_field_chain_cache_returns_independent_lists(self):
        _cached_join_field_chain.cache_clear()

        with patch("posthog.hogql.database.utils.parse_expr", wraps=parse_expr) as parser:
            first = get_join_field_chain("person.id")
            assert first is not None
            first.append("changed")
            second = get_join_field_chain("person.id")

        assert second == ["person", "id"]
        assert parser.call_count == 1

    @parameterized.expand(
        [
            ("plain_field", "person.id", ["person", "id"]),
            ("call_wrapping_field", "JSONExtractString(metadata, 'id')", ["metadata"]),
            (
                "if_with_field_in_true_branch",
                "if(event = 'SaveProduct', properties.merchant_domain, NULL)",
                ["properties", "merchant_domain"],
            ),
            ("comparison_without_field", "'a' = 'b'", None),
        ]
    )
    def test_get_join_field_chain_handles_conditional_calls(
        self, _name: str, join_key: str, expected_chain: Optional[list[str]]
    ):
        _cached_join_field_chain.cache_clear()
        assert get_join_field_chain(join_key) == expected_chain

    def test_slim_pickle_state_falls_back_when_private_or_extra_present(self):
        # Slim path: a plain field round-trips its values.
        field = StringDatabaseField(name="col")
        restored = pickle.loads(pickle.dumps(field, protocol=pickle.HIGHEST_PROTOCOL))
        assert restored == field and restored.name == "col"

        # extra/private set: must fall back to full state so they survive the round-trip.
        with_private = StringDatabaseField(name="col")
        object.__setattr__(with_private, "__pydantic_private__", {"secret": 1})
        restored_private = pickle.loads(pickle.dumps(with_private, protocol=pickle.HIGHEST_PROTOCOL))
        assert restored_private.__pydantic_private__ == {"secret": 1}

        with_extra = StringDatabaseField(name="col")
        object.__setattr__(with_extra, "__pydantic_extra__", {"extra_key": "value"})
        restored_extra = pickle.loads(pickle.dumps(with_extra, protocol=pickle.HIGHEST_PROTOCOL))
        assert restored_extra.__pydantic_extra__ == {"extra_key": "value"}

    def test_catalog_pickle_allowlist_covers_every_catalog_class(self):
        # A missing allowlist entry (e.g. a product mounts a static catalog table without touching
        # _CATALOG_PICKLE_MODULES) already fails the round-trip tests above, but with a bare
        # UnpicklingError — this failure names the offending module and the fix.
        modules: set[str] = set()

        class RecordingUnpickler(pickle.Unpickler):
            def find_class(self, module: str, name: str) -> Any:
                modules.add(module)
                return super().find_class(module, name)

        blob = pickle.dumps(_construct_database_root_node(include_posthog_tables=True), pickle.HIGHEST_PROTOCOL)
        RecordingUnpickler(io.BytesIO(blob)).load()

        unlisted = {
            module
            for module in modules
            if not module.startswith(_CATALOG_PICKLE_MODULE_PREFIXES) and module not in _CATALOG_PICKLE_MODULES
        }
        assert not unlisted, (
            f"The static HogQL catalog pickles classes from modules the restricted unpickler rejects: "
            f"{sorted(unlisted)}. Add each module to _CATALOG_PICKLE_MODULES in "
            f"posthog/hogql/database/database.py, or the catalog will fail to load at request time."
        )

    def test_catalog_unpickler_allowlists_catalog_classes_and_rejects_others(self):
        # Restricted unpickler resolves catalog classes but rejects anything else, so a tampered blob
        # can't instantiate code-execution gadgets.
        unpickler = _CatalogUnpickler(io.BytesIO(b""))
        assert unpickler.find_class("posthog.hogql.database.models", "StringDatabaseField") is not None
        assert unpickler.find_class("posthog.clickhouse.workload", "Workload") is not None
        for module, name in [
            ("os", "system"),
            ("builtins", "eval"),
            ("subprocess", "Popen"),
            ("posthog.models", "Team"),
        ]:
            with self.assertRaises(pickle.UnpicklingError):
                unpickler.find_class(module, name)


def _catalog_node(names: list[str]) -> TableNode:
    root = TableNode(name="root", children={})
    for name in names:
        node = root
        for part in name.split("."):
            node = node.children.setdefault(part, TableNode(name=part, children={}))
        node.table = Table(fields={"id": StringDatabaseField(name="id")})
    return root


class TestTableNodeCaseInsensitiveLookup(TestCase):
    def _node(self, name: str = "leaf", *, case_insensitive: bool) -> TableNode:
        return TableNode(
            name=name,
            table=Table(fields={"id": StringDatabaseField(name="id")}),
            case_insensitive=case_insensitive,
        )

    def test_exact_match_wins_over_case_insensitive(self):
        ci = self._node(case_insensitive=True)
        exact = self._node(case_insensitive=False)
        root = TableNode(name="root", children={"NATION": ci, "nation": exact})

        assert root.get_child(["nation"]) is exact
        assert root.get_child(["NATION"]) is ci
        assert root.get_child(["NaTiOn"]) is ci

    def test_only_opted_in_children_match_case_insensitively(self):
        root = TableNode(name="root", children={"events": self._node(case_insensitive=False)})

        assert root.has_child(["events"])
        assert not root.has_child(["EVENTS"])

    def test_collision_keeps_first_child_in_iteration_order(self):
        first = self._node(case_insensitive=True)
        second = self._node(case_insensitive=True)
        root = TableNode(name="root", children={"Nation": first, "NATION": second})

        assert root.get_child(["nation"]) is first

    def test_lookup_sees_child_replaced_through_add_child(self):
        root = TableNode(name="root", children={"Nation": self._node("Nation", case_insensitive=True)})
        assert root.has_child(["nation"])  # warms the case-insensitive index

        root.add_child(self._node("Nation", case_insensitive=False), children_conflict_mode="override")

        assert root.has_child(["Nation"])
        assert not root.has_child(["nation"])

    def test_lookup_sees_externally_removed_child(self):
        root = TableNode(name="root", children={"Nation": self._node("Nation", case_insensitive=True)})
        assert root.has_child(["nation"])  # warms the case-insensitive index

        del root.children["Nation"]

        assert not root.has_child(["nation"])


class TestUnknownTableSuggestions(TestCase):
    @parameterized.expand(
        [
            ("ai_events", False),
            ("trace_spans", False),
            ("trace_attributes", False),
            ("metrics", False),
            ("metric_samples", False),
            ("trace_spans", True),
            ("trace_attributes", True),
        ]
    )
    def test_missing_posthog_namespace(self, table_name: str, direct_query: bool) -> None:
        database = Database()
        if direct_query:
            database._connection_id = "test-connection"
            database.apply_schema_scope()
        with self.assertRaises(QueryError) as error:
            database.get_table(table_name)
        if direct_query:
            assert str(error.exception) == f"Unknown table `{table_name}`."
        else:
            assert str(error.exception) == f"Unknown table `{table_name}`. Did you mean: posthog.{table_name}?"
            assert database.get_table(f"posthog.{table_name}") is not None

    @parameterized.expand([("metrics", True), ("error_tracking_recent_issue_state", False)])
    def test_does_not_suggest_denied_or_hidden_namespaced_tables(self, table_name: str, denied: bool) -> None:
        database = Database()
        if denied:
            del database.tables.children["posthog"].children[table_name]
            assert database._is_warehouse_table_denied(DataWarehouseTable(name=f"posthog.{table_name}"))
            with self.assertRaises(TableAccessDeniedError):
                database.get_table(f"posthog.{table_name}")
        with self.assertRaises(QueryError) as error:
            database.get_table(table_name)
        assert f"posthog.{table_name}" not in str(error.exception)

    @parameterized.expand([("events", "evnts"), ("posthog.metrics", "metrics")])
    def test_denied_warehouse_name_does_not_hide_a_resolvable_suggestion(
        self, table_name: str, unknown_name: str
    ) -> None:
        database = Database()
        table = database.get_table(table_name)
        assert database._is_warehouse_table_denied(DataWarehouseTable(name=table_name))
        assert database.get_table(table_name) is table
        with self.assertRaises(QueryError) as error:
            database.get_table(unknown_name)
        assert str(error.exception) == f"Unknown table `{unknown_name}`. Did you mean: {table_name}?"

    @parameterized.expand(
        [
            (
                "cross_namespace_candidate_is_not_suggested",
                [],
                ["stg_customer_orders"],
                "warehouse.customer_orders",
                "Unknown table `warehouse.customer_orders`.",
            ),
            (
                "same_namespace_typo_is_suggested",
                ["warehouse.customer_order"],
                [],
                "warehouse.customer_orders",
                "Unknown table `warehouse.customer_orders`. Did you mean: warehouse.customer_order?",
            ),
            (
                "unqualified_name_still_reaches_qualified_candidate",
                ["warehouse.customer_orders"],
                [],
                "customer_orders",
                "Unknown table `customer_orders`. Did you mean: warehouse.customer_orders?",
            ),
            (
                "misspelled_schema_is_resolved_to_the_closest_one",
                ["warehouse.customer_orders"],
                [],
                "warehous.customer_orders",
                "Unknown table `warehous.customer_orders`. Did you mean: warehouse.customer_orders?",
            ),
            (
                "unrelated_schema_is_not_resolved_to_any_other",
                ["warehouse.customer_orders"],
                ["stg_customer_orders"],
                "public.customer_orders",
                "Unknown table `public.customer_orders`.",
            ),
            (
                "sibling_schema_on_one_connection_is_not_resolved_to_the_other",
                ["postgres.pg.customer_orders"],
                [],
                "postgres.ph3.customer_orders",
                "Unknown table `postgres.ph3.customer_orders`.",
            ),
        ]
    )
    def test_suggestions_stay_within_the_namespace_the_author_named(
        self,
        _name: str,
        warehouse_tables: list[str],
        views: list[str],
        missing_table: str,
        expected_message: str,
    ):
        database = Database()
        database._add_warehouse_tables(_catalog_node(warehouse_tables))
        database._add_views(_catalog_node(views))

        with self.assertRaises(QueryError) as error:
            database.get_table(missing_table)

        assert str(error.exception) == expected_message


class TestResolveTypesFromTable(TestCase):
    @parameterized.expand(
        [
            ("logs", log_traffic_fields()["$virt_traffic_type"], ast.StringType(nullable=True)),
            ("events", create_traffic_type_field("$virt_traffic_type"), ast.StringType(nullable=False)),
            ("events", create_is_bot_field("$virt_is_bot"), ast.BooleanType(nullable=True)),
        ]
    )
    def test_traffic_field_resolves_to_its_declared_type_without_expanding(
        self, table_name: str, field: ExpressionField, expected_type: ast.ConstantType
    ):
        context = HogQLContext(team_id=1, database=Database())

        resolved = resolve_types_from_table(field.expr, [table_name], context, "hogql")

        assert resolved.type is not None
        assert resolved.type.resolve_constant_type(context) == expected_type
        assert resolved.to_hogql() == field.expr.to_hogql()


class TestDatabase(BaseTest, QueryMatchingTest):
    snapshot: Any
    allow_dual_schema_snapshots = True

    def assertPrintedSqlMatchesSnapshot(self, printed: str) -> None:
        normalized_sql = pretty_print_in_tests(printed, self.team.pk)
        use_new_events_schema_snapshot = (
            settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA and "events_json" in normalized_sql.lower()
        )

        assert normalized_sql == self._schema_snapshot(use_new_events_schema_snapshot)

    def test_create_hogql_database_team_id_and_team_must_be_the_same(self):
        with self.assertRaises(ValueError, msg="team_id and team must be the same"):
            Database.create_for(team_id=self.team.pk + 1, team=self.team)

    def test_create_hogql_database_must_have_either_team_id_or_team(self):
        with self.assertRaises(ValueError, msg="Either team_id or team must be provided"):
            Database.create_for()

    def test_create_hogql_database_raises_query_error_for_missing_team(self):
        missing_team_id = self.team.pk + 10_000
        with self.assertRaises(QueryError) as cm:
            Database.create_for(team_id=missing_team_id)
        self.assertIn(str(missing_team_id), str(cm.exception))

    def test_create_hogql_database_records_duration_metrics(self):
        with patch("posthog.hogql.database.database._OTEL_DATABASE.record_histogram_twin") as record:
            Database.create_for(team=self.team)

        assert {call.args[2]["phase"] for call in record.call_args_list} == {
            "fetch_sources",
            "build_from_sources",
            "total",
        }

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_serialize_database_no_person_on_events(self):
        with override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=False):
            database = Database.create_for(team=self.team, user=self.user)
            serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

            assert (
                json.dumps(
                    {table_name: table.model_dump() for table_name, table in serialized_database.items()}, indent=4
                )
                == self.snapshot
            )

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_serialize_database_with_person_on_events_enabled(self):
        with override_settings(PERSON_ON_EVENTS_OVERRIDE=True):
            database = Database.create_for(team=self.team, user=self.user)
            serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

            assert (
                json.dumps(
                    {table_name: table.model_dump() for table_name, table in serialized_database.items()}, indent=4
                )
                == self.snapshot
            )

    @parameterized.expand([False, True])
    def test_can_select_from_each_table_at_all(self, poe_enabled: bool) -> None:
        with override_settings(PERSON_ON_EVENTS_OVERRIDE=poe_enabled):
            database = Database.create_for(team=self.team)
            serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))
            for table_name, table in serialized_database.items():
                columns = [
                    field.name
                    for field in table.fields.values()
                    if field.chain is None and field.table is None and field.fields is None
                ]

                execute_hogql_query(
                    f"SELECT {','.join(columns)} FROM {table_name}",
                    team=self.team,
                    pretty=False,
                )

    def test_survey_response_keeps_the_type_of_its_expansion(self):
        context = HogQLContext(team_id=self.team.pk, team=self.team, database=Database())

        resolved = resolve_types_from_table(
            parse_expr("getSurveyResponse(0, 'question-id', true)"), ["events"], context, "hogql"
        )

        assert resolved.type is not None
        assert isinstance(resolved.type.resolve_constant_type(context), ast.ArrayType)

    def test_serialize_database_posthog_table(self):
        database = Database.create_for(team=self.team)
        serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        posthog_table_names = database.get_posthog_table_names()
        for table_name in posthog_table_names:
            assert serialized_database.get(table_name) is not None

    @parameterized.expand([(True,), (False,)])
    def test_flag_evaluations_visibility_follows_the_table_gate(self, table_enabled: bool) -> None:
        with patch(
            "products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled",
            return_value=table_enabled,
        ):
            database = Database.create_for(team=self.team)
            context = HogQLContext(team_id=self.team.pk, database=database)
            serialized = database.serialize(context, include_hidden_posthog_tables=True)

            assert (
                "posthog.flag_evaluations" in database.get_posthog_table_names(include_hidden=True)
            ) is table_enabled
            assert ("posthog.flag_evaluations" in serialized) is table_enabled

            # The person traverser is the part that resolves through a virtual subtable rather than
            # straight to a column, so the query exercises that rather than a bare one.
            query = "SELECT flag_key, person.id, `$group_0` FROM posthog.flag_evaluations"
            if table_enabled:
                execute_hogql_query(query, team=self.team, pretty=False)
            else:
                with pytest.raises(QueryError, match="Unknown table"):
                    execute_hogql_query(query, team=self.team, pretty=False)

    @parameterized.expand(
        [
            param(f"{case.args[0]}_{builder}", builder, *case.args[1:], **case.kwargs)
            for case in [
                param("events_mode", FlagEvaluationsMode.EVENTS, False, table_in_catalog=False),
                # DEBUG puts the table in the catalog on EVENTS, but events still holds every flag call.
                param("events_mode_under_debug", FlagEvaluationsMode.EVENTS, False, debug=True),
                param("events_mode_on_cloud", FlagEvaluationsMode.EVENTS, False, cloud=True),
                param(
                    "events_mode_with_the_table_forced_in",
                    FlagEvaluationsMode.EVENTS,
                    False,
                    include_flag_evaluations_table=True,
                ),
                param("read_mode", FlagEvaluationsMode.READ_FLAG_EVALUATIONS, True),
                param(
                    "read_mode_with_the_union_flag_off",
                    FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                    True,
                    union_flag_enabled=False,
                ),
                param(
                    "read_mode_with_reads_forced_to_events",
                    FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                    False,
                    reads_forced_to_events=True,
                ),
                param("only_mode", FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY, True),
                param(
                    "only_mode_with_the_union_flag_off",
                    FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                    True,
                    union_flag_enabled=False,
                ),
                param(
                    "only_mode_with_the_union_disabled",
                    FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                    True,
                    union_disabled=True,
                ),
                # The switch skips FLAG_EVALUATIONS_ONLY, whose flag calls are no longer in events.
                param(
                    "only_mode_with_reads_forced_to_events",
                    FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                    True,
                    reads_forced_to_events=True,
                ),
                param(
                    "only_mode_without_the_table",
                    FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                    False,
                    include_flag_evaluations_table=False,
                    table_in_catalog=False,
                ),
            ]
            for builder in ("full", "posthog_tables")
            # The built-in-only database takes no override of the table gate.
            if builder == "full" or "include_flag_evaluations_table" not in case.kwargs
        ]
    )
    def test_flag_call_reads_follow_the_read_mode_and_the_union_flag(
        self,
        _name: str,
        builder: Literal["full", "posthog_tables"],
        mode: FlagEvaluationsMode,
        expected: bool,
        reads_forced_to_events: bool = False,
        debug: bool = False,
        cloud: bool = False,
        include_flag_evaluations_table: bool | None = None,
        union_flag_enabled: bool = True,
        table_in_catalog: bool = True,
        union_disabled: bool = False,
    ) -> None:
        enabled_flags = {"hogql-flag-calls-union"} if union_flag_enabled else set()
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization, defaults={"flag_evaluations_mode": mode}
        )

        with (
            override_settings(DEBUG=debug),
            self.is_cloud(cloud),
            override_instance_config("FLAG_EVALUATIONS_READS_FORCE_EVENTS", reads_forced_to_events),
            override_instance_config("FLAG_EVALUATIONS_UNION_DISABLED", union_disabled),
            patch(
                "posthog.hogql.database.database.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: key in enabled_flags,
            ),
        ):
            database = (
                Database.create_for(team=self.team, include_flag_evaluations_table=include_flag_evaluations_table)
                if builder == "full"
                else Database.create_for_posthog_tables(self.team)
            )

        assert database.organization_reads_flag_calls_from_flag_evaluations is expected
        assert database.has_table(["posthog", "flag_evaluations"]) is table_in_catalog
        # The build adds the union table only when the table gate is on. The override skips that gate.
        union_expected = table_in_catalog and include_flag_evaluations_table is None and not union_disabled
        assert database.flag_calls_union_enabled is union_expected
        assert database.has_table(["posthog", "events_with_flag_calls"]) is union_expected
        assert database.flag_calls_union_opted_in is (
            union_expected and union_flag_enabled and expected and mode == FlagEvaluationsMode.READ_FLAG_EVALUATIONS
        )
        context = HogQLContext(team_id=self.team.pk, database=database)
        assert "posthog.events_with_flag_calls" not in database.serialize(context, include_hidden_posthog_tables=True)

    def test_serialize_database_skips_hidden_tables(self):
        database = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, database=database)
        serialized = database.serialize(context, include_hidden_posthog_tables=True)

        assert "posthog.error_tracking_recent_issue_state" not in serialized
        assert database.has_table("posthog.error_tracking_recent_issue_state")

    def test_serialize_database_without_fields_matches_full_metadata(self):
        credential = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        warehouse_table = DataWarehouseTable.objects.create(
            name="warehouse_table",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
            row_count=42,
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="warehouse_view",
            query={"query": "SELECT id FROM warehouse_table"},
            columns={"id": "String"},
            table=warehouse_table,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
        )

        database = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, database=database)
        full = database.serialize(context, include_hidden_posthog_tables=True)
        shallow = database.serialize(context, include_hidden_posthog_tables=True, include_fields=False)

        assert set(shallow.keys()) == set(full.keys())
        assert "warehouse_table" in shallow
        assert "warehouse_view" in shallow
        for table_name, shallow_table in shallow.items():
            assert shallow_table.fields == {}, table_name
            assert shallow_table.model_dump(exclude={"fields"}) == full[table_name].model_dump(exclude={"fields"}), (
                table_name
            )

    def test_serialize_database_include_only_returns_same_fields_as_full_serialization(self):
        credential = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        DataWarehouseTable.objects.create(
            name="warehouse_table",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="acme",
            connection_id="acme",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.HUBSPOT,
            prefix="acme",
        )
        sourced_table = DataWarehouseTable.objects.create(
            name="acme_contacts",
            format="Parquet",
            team=self.team,
            credential=credential,
            external_data_source=source,
            url_pattern="https://bucket.s3/contacts/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        sourced_key = get_data_warehouse_table_name(source, sourced_table.name)

        database = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, database=database)
        full = database.serialize(context, include_hidden_posthog_tables=True)
        subset = database.serialize(
            context, include_only={"events", "warehouse_table", sourced_key}, include_hidden_posthog_tables=True
        )

        assert sourced_key != sourced_table.name
        assert set(subset.keys()) == {"events", "warehouse_table", sourced_key}
        for table_name, subset_table in subset.items():
            assert subset_table == full[table_name], table_name

    def test_apply_schema_scope_removes_lazy_joins_to_hidden_direct_tables(self):
        database = Database()
        events = PostgresTable(
            name="events",
            fields={
                "dashboard": LazyJoin(
                    from_field=["dashboard_id"],
                    to_field=["id"],
                    join_table="direct_table",
                    resolver=FOREIGN_KEY,
                )
            },
            postgres_table_name="events",
        )
        direct_table = PostgresTable(name="direct_table", fields={}, postgres_table_name="direct_table")

        database.tables.add_child(TableNode(name="events", table=events))
        database.tables.add_child(TableNode(name="direct_table", table=direct_table))
        database._warehouse_table_names = ["direct_table"]
        database._direct_access_warehouse_table_names = {"direct_table"}

        database.apply_schema_scope()

        assert database.has_table("events")
        assert not database.has_table("direct_table")
        assert "dashboard" not in cast(PostgresTable, database.get_table("events")).fields

    def test_serialize_database_deleted_saved_query(self):
        saved_query_name = "deleted_saved_query"
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="DELETED",
            query={
                "kind": "HogQLQuery",
                "query": "select event as event from events LIMIT 100",
            },
            deleted=True,
            deleted_name=saved_query_name,
        )

        database = Database.create_for(team=self.team)
        serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert saved_query_name not in serialized_database
        assert saved_query_name not in database._view_table_names
        assert "DELETED" not in serialized_database
        assert "DELETED" not in database._view_table_names

    def test_serialize_database_warehouse_table_s3_with_unknown_field(self):
        credentials = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        DataWarehouseTable.objects.create(
            name="table_1",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "UnknownDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
            row_count=100,
        )

        database = Database.create_for(team=self.team)
        serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        table = cast(DatabaseSchemaDataWarehouseTable | None, serialized_database.get("table_1"))
        assert table is not None
        assert table.row_count == 100

        field = table.fields.get("id")
        assert field is not None
        assert field.type == "unknown"
        assert field.schema_valid is True

    def test_serialize_database_warehouse_table_s3(self):
        credentials = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        DataWarehouseTable.objects.create(
            name="table_1",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

        database = Database.create_for(team=self.team)
        serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        table = cast(DatabaseSchemaDataWarehouseTable | None, serialized_database.get("table_1"))
        assert table is not None
        assert len(table.fields.keys()) == 1
        assert table.source is None
        assert table.schema_ is None

        field = table.fields.get("id")
        assert field is not None
        assert field.name == "id"
        assert field.type == "string"
        assert field.schema_valid is True

    def test_serialize_database_warehouse_table_s3_with_legacy_column_shape(self):
        credentials = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        DataWarehouseTable.objects.create(
            name="table_1",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": "Nullable(String)"},
        )

        database = Database.create_for(team=self.team)
        serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        table = cast(DatabaseSchemaDataWarehouseTable | None, serialized_database.get("table_1"))
        assert table is not None

        field = table.fields.get("id")
        assert field is not None
        assert field.name == "id"
        assert field.type == "string"
        assert field.schema_valid is True

    def test_warehouse_table_names_do_not_leak_between_database_instances(self):
        credentials = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        DataWarehouseTable.objects.create(
            name="team_1_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

        team_1_database = Database.create_for(team=self.team)
        assert "team_1_table" in team_1_database.get_warehouse_table_names()

        other_organization = Organization.objects.create(name="other_org")
        other_team = Team.objects.create(organization=other_organization)
        team_2_database = Database.create_for(team=other_team)

        assert "team_1_table" not in team_2_database.get_warehouse_table_names()

    def test_root_tables_do_not_leak_between_database_instances(self):
        first_root = build_database_root_node()
        second_root = build_database_root_node()

        assert first_root.children["events"] is not second_root.children["events"]

        first_database = Database()
        second_database = Database()

        assert first_database.tables.children["events"] is not second_database.tables.children["events"]

        first_database.tables.children["events"].table = None

        assert second_database.tables.children["events"].table is not None

    def test_serialize_database_warehouse_with_deleted_joins(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="event",
            joining_table_name="groups",
            joining_table_key="key",
            field_name="some_field",
            deleted=True,
        )

        database = Database.create_for(team=self.team)
        serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        events_table = serialized_database.get("events")
        assert events_table is not None

        joined_field = events_table.fields.get("some_field")
        assert joined_field is None

    def test_serialize_database_warehouse_table_s3_with_hyphens(self):
        credentials = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        DataWarehouseTable.objects.create(
            name="table_1",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="https://bucket.s3/data/*",
            columns={
                "id-hype": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}
            },
            row_count=100,
        )

        database = Database.create_for(team=self.team)
        serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        table = cast(DatabaseSchemaDataWarehouseTable | None, serialized_database.get("table_1"))
        assert table is not None
        assert table.row_count == 100

        field = table.fields.get("id-hype")
        assert field is not None
        assert field.name == "id-hype"
        assert field.hogql_value == "`id-hype`"

    @parameterized.expand(
        [
            ("synced", "2024-01-01", "2024-01-01 00:00:00+00:00"),
            ("never_synced", None, None),
        ]
    )
    def test_serialize_database_warehouse_table_source(
        self, _name: str, last_synced_at: str | None, expected_last_synced_at: str | None
    ) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )
        credentials = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        warehouse_table = DataWarehouseTable.objects.create(
            name="stripe_table_1",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            external_data_source_id=source.id,
            credential=credentials,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        schema = ExternalDataSchema.objects.create(
            team=self.team,
            name="table_1",
            source=source,
            table=warehouse_table,
            should_sync=True,
            last_synced_at=last_synced_at,
            # No status but should be completed because a data warehouse table already exists
        )

        database = Database.create_for(team=self.team)
        serialized_database = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        table = cast(DatabaseSchemaDataWarehouseTable | None, serialized_database.get("stripe.table_1"))
        assert table is not None
        assert len(table.fields.keys()) == 1

        # The table is also queryable by its raw underscore name, so it must be surfaced for search
        assert table.search_aliases == ["stripe_table_1"]

        assert table.source is not None
        assert table.source.id == str(source.id)
        assert table.source.status == "Completed"
        assert table.source.source_type == "Stripe"

        assert table.schema_ is not None
        assert table.schema_.id == str(schema.id)
        assert table.schema_.name == "table_1"
        assert table.schema_.should_sync is True
        assert table.schema_.incremental is False
        assert table.schema_.status is None
        assert table.schema_.last_synced_at == expected_last_synced_at

        field = table.fields.get("id")
        assert field is not None
        assert field.name == "id"
        assert field.hogql_value == "id"
        assert field.type == "string"
        assert field.schema_valid is True

    @parameterized.expand(
        [
            param("running_by_dotted_name", schema={"status": "Running"}, queried="stripe.charges", hint="running"),
            param("running_by_row_name", schema={"status": "Running"}, queried="stripe_charges", hint="running"),
            param("never_started", schema={"status": None}, queried="stripe.charges", hint="running"),
            param("failed", schema={"status": "Failed"}, queried="stripe.charges", hint="failed"),
            param(
                "prefixed_source_with_dotted_schema",
                prefix="dev_",
                schema={"name": "public.orders", "status": "Running"},
                queried="stripe.dev.public__orders",
                hint="running",
            ),
            param("sync_turned_off", schema={"status": "Failed", "should_sync": False}, queried="stripe.charges"),
            param("deleted_schema", schema={"status": "Running", "deleted": True}, queried="stripe.charges"),
            param(
                "first_sync_complete_without_table",
                schema={"status": "Completed", "initial_sync_complete": True},
                queried="stripe.charges",
            ),
            param("other_teams_schema", schema={"status": "Running"}, queried="stripe.charges", other_team=True),
            param("unrelated_name", schema={"status": "Running"}, queried="stripe.refunds"),
            param(
                "typo_of_synced_table_keeps_suggestion",
                schema={"status": "Running"},
                queried="stripe.invoice",
                expected_message="Unknown table `stripe.invoice`. Did you mean: stripe.invoices?",
            ),
        ]
    )
    def test_unknown_table_says_when_first_sync_has_not_created_it(
        self,
        _name: str,
        schema: dict[str, Any],
        queried: str,
        hint: str | None = None,
        prefix: str | None = None,
        other_team: bool = False,
        expected_message: str | None = None,
    ):
        credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team)
        own_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="own",
            connection_id="own",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix=prefix,
        )
        synced_table = DataWarehouseTable.objects.create(
            name="stripe_invoices",
            format="Parquet",
            team=self.team,
            external_data_source=own_source,
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        ExternalDataSchema.objects.create(team=self.team, name="invoices", source=own_source, table=synced_table)

        schema_team = self.team
        if other_team:
            schema_team = Team.objects.create(organization=Organization.objects.create(name="other_org"))
        pending_source = (
            ExternalDataSource.objects.create(
                team=schema_team,
                source_id="other",
                connection_id="other",
                status=ExternalDataSource.Status.COMPLETED,
                source_type=ExternalDataSourceType.STRIPE,
            )
            if other_team
            else own_source
        )
        ExternalDataSchema.objects.create(
            team=schema_team, source=pending_source, **{"name": "charges", "should_sync": True, **schema}
        )

        database = Database.create_for(team=self.team)

        assert database.get_table(f"{'stripe.dev' if prefix else 'stripe'}.invoices").name is not None
        with self.assertRaises(QueryError) as error:
            database.get_table(queried)

        if expected_message is None:
            expected_message = {
                None: f"Unknown table `{queried}`.",
                "running": f"Unknown table `{queried}`: its first sync has not finished, so the table does not exist "
                "yet. Check the sync status on the source page.",
                "failed": f"Unknown table `{queried}`: its first sync failed, so the table does not exist yet. "
                "Open the source page to see why.",
            }[hint]
        assert str(error.exception) == expected_message

    def test_unknown_table_loads_first_sync_names_once_and_never_during_build(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="own",
            connection_id="own",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )
        ExternalDataSchema.objects.create(team=self.team, name="charges", source=source, status="Running")

        sources = Database._fetch_sources(team=self.team)
        with self.assertNumQueries(0):
            database = Database._build_from_sources(sources)

        with self.assertNumQueries(1):
            for name in ["stripe.charges", "stripe.refunds", "stripe.charges", "nope"]:
                with self.assertRaises(QueryError):
                    database.get_table(name)

    def _create_warehouse_table(self, *, name, url_pattern, source=None, credential=None):
        return DataWarehouseTable.objects.create(
            name=name,
            format="Parquet",
            team=self.team,
            external_data_source=source,
            credential=credential,
            url_pattern=url_pattern,
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

    def test_create_hogql_database_ignores_tables_of_deleted_sources(self):
        # A table left behind by a soft-deleted source must not shadow the live table that a
        # re-connected source created under the same name (the orphan-table resolution bug).
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="k", access_secret="s")

        deleted_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="old",
            connection_id="old",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )
        # Created first, so without the fix it would win the first-come tree insertion. Mark the
        # source — not the table — deleted to reproduce the orphan state (table.deleted stays False).
        self._create_warehouse_table(
            name="pull_requests", url_pattern="s3://orphan/*", source=deleted_source, credential=credential
        )
        deleted_source.deleted = True
        deleted_source.save()

        live_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="new",
            connection_id="new",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )
        self._create_warehouse_table(
            name="pull_requests", url_pattern="s3://live/*", source=live_source, credential=credential
        )

        database = Database.create_for(team=self.team)

        assert database.has_table("pull_requests")
        assert cast(HogQLDataWarehouseTable, database.get_table("pull_requests")).url == "s3://live/*"

    def test_create_hogql_database_keeps_self_managed_table_without_source(self):
        # Guards the deleted-source exclusion against the Django exclude()-with-NULL gotcha:
        # a self-managed table (no source) must still resolve.
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="k", access_secret="s")
        table = self._create_warehouse_table(name="self_managed", url_pattern="s3://self/*", credential=credential)

        database = Database.create_for(team=self.team)
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert database.has_table("self_managed")
        assert cast(HogQLDataWarehouseTable, database.get_table("self_managed")).url == "s3://self/*"
        assert serialized["self_managed"].id == str(table.id)

    def test_table_with_another_teams_credential_does_not_print(self):
        other_team = Team.objects.create(organization=Organization.objects.create(name="other_org"))
        credential = DataWarehouseCredential.objects.create(team=other_team, access_key="k", access_secret="s")
        self._create_warehouse_table(
            name="self_managed", url_pattern="https://bucket.example.com/data/*", credential=credential
        )

        database = Database.create_for(team=self.team)
        context = HogQLContext(team_id=self.team.pk, database=database)

        with self.assertRaises(ExposedHogQLError):
            database.get_table("self_managed").to_printed_clickhouse(context)

    def test_view_does_not_resolve_to_another_teams_backing_table(self):
        other_team = Team.objects.create(organization=Organization.objects.create(name="other_org"))
        backing_table = DataWarehouseTable.objects.create(
            name="backing_table",
            format="Parquet",
            team=other_team,
            url_pattern="https://bucket.example.com/other/*",
            columns={"id": "String"},
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="a_view",
            query={"query": "SELECT 1 AS id"},
            columns={"id": "String"},
            table=backing_table,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
        )

        modifiers = create_default_modifiers_for_team(
            self.team, modifiers=HogQLQueryModifiers(useMaterializedViews=True)
        )
        database = Database.create_for(team=self.team, modifiers=modifiers)

        assert isinstance(database.get_table("a_view"), SavedQuery)

    def test_create_hogql_database_resolves_duplicate_live_table_names_to_newest(self):
        # Two live tables share a name (e.g. a re-sync produced a duplicate): newest wins.
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="k", access_secret="s")
        older = self._create_warehouse_table(name="pull_requests", url_pattern="s3://older/*", credential=credential)
        newer = self._create_warehouse_table(name="pull_requests", url_pattern="s3://newer/*", credential=credential)

        # Pin created_at explicitly (bypasses auto_now_add) so the tiebreak is deterministic.
        DataWarehouseTable.objects.filter(pk=older.pk).update(created_at="2024-01-01T00:00:00+00:00")
        DataWarehouseTable.objects.filter(pk=newer.pk).update(created_at="2024-06-01T00:00:00+00:00")

        database = Database.create_for(team=self.team)
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert cast(HogQLDataWarehouseTable, database.get_table("pull_requests")).url == "s3://newer/*"
        assert serialized["pull_requests"].id == str(newer.id)

    def test_serialize_database_warehouse_table_source_query_count(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id_1",
            connection_id="connection_id_1",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )
        credentials = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        warehouse_table = DataWarehouseTable.objects.create(
            name="table_1",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            external_data_source_id=source.id,
            credential=credentials,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            name="table_1",
            source=source,
            table=warehouse_table,
            should_sync=True,
            last_synced_at="2024-01-01",
        )

        database = Database.create_for(team=self.team)
        with self.assertNumQueries(2):
            database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        for i in range(5):
            source = ExternalDataSource.objects.create(
                team=self.team,
                source_id=f"source_id_{i + 2}",
                connection_id=f"connection_id_{i + 2}",
                status=ExternalDataSource.Status.COMPLETED,
                source_type=ExternalDataSourceType.STRIPE,
            )
            warehouse_table = DataWarehouseTable.objects.create(
                name=f"table_{i + 2}",
                format="Parquet",
                team=self.team,
                external_data_source=source,
                external_data_source_id=source.id,
                credential=credentials,
                url_pattern="https://bucket.s3/data/*",
                columns={
                    "id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}
                },
            )
            ExternalDataSchema.objects.create(
                team=self.team,
                name=f"table_{i + 2}",
                source=source,
                table=warehouse_table,
                should_sync=True,
                last_synced_at="2024-01-01",
            )

        database = Database.create_for(team=self.team)

        with self.assertNumQueries(2):
            database.serialize(HogQLContext(team_id=self.team.pk, database=database))

    @patch("posthog.hogql.query.sync_execute", return_value=([], []))
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_database_with_warehouse_tables(self, patch_execute):
        credential = DataWarehouseCredential.objects.create(
            team=self.team, access_key="_accesskey", access_secret="_secret"
        )
        DataWarehouseTable.objects.create(
            name="whatever",
            team=self.team,
            columns={"id": "String"},
            credential=credential,
            url_pattern="",
        )
        Database.create_for(team=self.team)

        response = execute_hogql_query(
            "select * from whatever",
            team=self.team,
            pretty=False,
        )

        self.assertEqual(
            response.clickhouse,
            f"SELECT whatever.id AS id FROM s3(%(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s, %(hogql_val_1)s, %(hogql_val_2)s) AS whatever LIMIT 100 SETTINGS readonly=2, max_execution_time=60, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0",
        )

    def _load_revenue_analytics_config(self) -> None:
        # The build reads the revenue analytics config once per Team instance. Load it before counting,
        # so that the counts cover only the queries that grow with the warehouse rows.
        _ = self.team.revenue_analytics_config

    @snapshot_postgres_queries
    @patch("posthog.hogql.query.sync_execute", return_value=([], []))
    def test_database_with_warehouse_tables_and_saved_queries_n_plus_1(self, patch_execute):
        # +1 vs the pre-bulk-credential baseline: one bulk credential fetch replaces the per-row
        # credential joins (decrypt once per credential, not per table/view). +1 more for the
        # organization's flag_evaluations mode, which is_flag_evaluations_table_enabled reads once per build.
        max_queries = FuzzyInt(7, 10)
        credential = DataWarehouseCredential.objects.create(
            team=self.team, access_key="_accesskey", access_secret="_secret"
        )
        DataWarehouseTable.objects.create(
            name="whatever",
            team=self.team,
            columns={"id": "String"},
            credential=credential,
            url_pattern="",
        )

        for i in range(5):
            new_credential = DataWarehouseCredential.objects.create(
                team=self.team, access_key="_accesskey", access_secret="_secret"
            )
            table = DataWarehouseTable.objects.create(
                name=f"whatever{i}",
                team=self.team,
                columns={"id": "String"},
                credential=new_credential,
                url_pattern="",
            )
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=f"whatever_view{i}",
                query={"query": f"SELECT id FROM whatever{i}"},
                columns={"id": "String"},
                table=table,
                status=DataWarehouseSavedQuery.Status.COMPLETED,
            )

        self._load_revenue_analytics_config()
        with self.assertNumQueries(max_queries):
            modifiers = create_default_modifiers_for_team(
                self.team, modifiers=HogQLQueryModifiers(useMaterializedViews=True)
            )
            Database.create_for(team=self.team, modifiers=modifiers)

        for i in range(5):
            table = DataWarehouseTable.objects.create(
                name=f"whatever{i + 5}",
                team=self.team,
                columns={"id": "String"},
                credential=new_credential,
                url_pattern="",
            )
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=f"whatever_view{i + 5}",
                query={"query": f"SELECT id FROM whatever{i + 5}"},
                columns={"id": "String"},
                table=table,
                status=DataWarehouseSavedQuery.Status.COMPLETED,
            )

        # initialization team query doesn't run; the extra query is the single bulk credential fetch
        # (credentials are decrypted once each here instead of re-decrypted per table/view row),
        # plus the saved-expressions fetch and the organization's flag_evaluations mode.
        # The custom MCP harness rules come from Redis, which the first build filled.
        with self.assertNumQueries(7):
            modifiers = create_default_modifiers_for_team(
                self.team, modifiers=HogQLQueryModifiers(useMaterializedViews=True)
            )
            Database.create_for(team=self.team, modifiers=modifiers)

    @parameterized.expand(
        [
            ("full", lambda team: Database.create_for(team=team)),
            (
                "posthog_tables",
                lambda team: Database.create_for_posthog_tables(
                    team, group_types=get_group_types_for_project(team.project_id)
                ),
            ),
        ]
    )
    def test_database_group_type_mappings(self, _name: str, build: Callable[[Team], Database]):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="test", group_type_index=0
        )
        invalidate_group_types_cache(self.team.project_id)
        db = build(self.team)

        assert db.get_table("events").fields["test"] == FieldTraverser(chain=["group_0"])

    def test_database_group_type_mappings_overwrite(self):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="event", group_type_index=0
        )
        invalidate_group_types_cache(self.team.project_id)
        db = Database.create_for(team=self.team)

        event_field = db.get_table("events").fields["event"]
        assert isinstance(event_field, StringDatabaseField)
        assert event_field.name == "event"
        assert event_field.nullable is False
        assert not event_field.array
        assert event_field.hidden is False

    def test_database_expression_fields(self):
        db = Database.create_for(team=self.team)

        numbers_table = db.get_table("numbers")
        numbers_table.fields["expression"] = ExpressionField(name="expression", expr=parse_expr("1 + 1"))
        numbers_table.fields["double"] = ExpressionField(name="double", expr=parse_expr("number * 2"))
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
            modifiers=create_default_modifiers_for_team(self.team),
        )

        sql = "select number, double, expression + number from numbers(2)"
        query, _ = prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")
        assert (
            query
            == f"SELECT numbers.number AS number, multiply(numbers.number, 2) AS double, plus(plus(1, 1), numbers.number) FROM numbers(2) AS numbers LIMIT {MAX_SELECT_RETURNED_ROWS}"
        ), query

        sql = "select double from (select double from numbers(2))"
        query, _ = prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")
        assert (
            query
            == f"SELECT double AS double FROM (SELECT multiply(numbers.number, 2) AS double FROM numbers(2) AS numbers) LIMIT {MAX_SELECT_RETURNED_ROWS}"
        ), query

        # expression fields are not included in select *
        sql = "select * from (select * from numbers(2))"
        query, _ = prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")
        assert (
            query
            == f"SELECT number AS number, expression AS expression, double AS double FROM (SELECT numbers.number AS number, plus(1, 1) AS expression, multiply(numbers.number, 2) AS double FROM numbers(2) AS numbers) LIMIT {MAX_SELECT_RETURNED_ROWS}"
        ), query

    def test_database_warehouse_joins(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="event",
            joining_table_name="groups",
            joining_table_key="key",
            field_name="some_field",
        )

        db = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        sql = "select some_field.key from events"
        prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")

    @patch("posthog.hogql.query.sync_execute", return_value=([], []))
    def test_build_from_sources_performs_no_io(self, patch_execute):
        # _fetch_sources does all the Postgres / feature-flag I/O; _build_from_sources must not query.
        credential = DataWarehouseCredential.objects.create(
            team=self.team, access_key="_accesskey", access_secret="_secret"
        )
        for i in range(3):
            DataWarehouseTable.objects.create(
                name=f"whatever{i}",
                team=self.team,
                columns={"id": "String"},
                credential=credential,
                url_pattern="",
            )
            saved_query = DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=f"whatever_view{i}",
                query={"query": f"SELECT id FROM whatever{i}"},
                columns={"id": "String"},
                status=DataWarehouseSavedQuery.Status.COMPLETED,
            )
            # Give the view a materialized backing table so the build exercises that path with no IO
            backing_table = DataWarehouseTable.objects.create(
                name=f"whatever_view{i}",
                team=self.team,
                columns={"id": "String"},
                credential=credential,
                url_pattern=saved_query.url_pattern,
            )
            saved_query.table = backing_table
            saved_query.save(update_fields=["table"])
        # Endpoint-origin saved query so the endpoint build loop is exercised under assertNumQueries(0).
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="whatever_endpoint",
            query={"query": "SELECT id FROM whatever0"},
            columns={"id": "String"},
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            origin=DataWarehouseSavedQuery.Origin.ENDPOINT,
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="event",
            joining_table_name="whatever0",
            joining_table_key="id",
            field_name="some_field",
        )

        # A dataWarehouseEventsModifier so the define_mappings path (get_clickhouse_column_type, the
        # events-join lookup) is also exercised under assertNumQueries(0) - it used to query per modifier.
        modifiers = create_default_modifiers_for_team(
            self.team,
            modifiers=HogQLQueryModifiers(
                useMaterializedViews=True,
                dataWarehouseEventsModifiers=[
                    DataWarehouseEventsModifier(
                        table_name="whatever0",
                        id_field="id",
                        timestamp_field="created_at",
                        distinct_id_field="id",
                    )
                ],
            ),
        )
        sources = Database._fetch_sources(team=self.team, modifiers=modifiers)

        with self.assertNumQueries(0):
            db = Database._build_from_sources(sources)

        # The warehouse table, saved query, endpoint view, join and modifier were all wired up without queries.
        assert db.has_table("whatever0")
        assert db.has_table("whatever_view0")
        assert db.has_table("whatever_endpoint")
        assert "some_field" in db.get_table("events").fields
        assert "timestamp" in db.get_table("whatever0").fields

    def test_event_modifier_fetch_is_one_query_for_all_names(self):
        found = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="found", query={"query": "SELECT 1 AS id"}, columns={"id": "String"}
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="soft_deleted",
            query={"query": "SELECT 2 AS id"},
            columns={"id": "String"},
            deleted=True,
        )

        def modifier(name: str) -> DataWarehouseEventsModifier:
            return DataWarehouseEventsModifier(
                table_name=name, id_field="id", timestamp_field="created_at", distinct_id_field="id"
            )

        def fetch(names: list[str]) -> tuple[int, dict]:
            modifiers = create_default_modifiers_for_team(
                self.team, modifiers=HogQLQueryModifiers(dataWarehouseEventsModifiers=[modifier(n) for n in names])
            )
            with CaptureQueriesContext(connection) as context:
                sources = Database._fetch_sources(team=self.team, modifiers=modifiers)
            return len(context.captured_queries), sources.event_modifier_saved_queries

        fetch(["found"])  # warm per-process caches so the measured fetches differ only in name count
        single_count, _ = fetch(["found"])
        triple_count, saved_queries = fetch(["found", "soft_deleted", "missing"])

        # One bulk query serves any number of modifier names.
        assert triple_count == single_count
        assert saved_queries["found"].id == found.id
        assert saved_queries["soft_deleted"] is None
        assert saved_queries["missing"] is None

    @staticmethod
    def _ran_source_fetch_queries(ctx: CaptureQueriesContext) -> bool:
        return any("datawarehouse" in query["sql"].lower() for query in ctx.captured_queries)

    def test_cached_sources_warm_build_runs_no_queries(self):
        credential = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        DataWarehouseTable.objects.create(
            name="cached_table", team=self.team, columns={"id": "String"}, credential=credential, url_pattern=""
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="cached_view",
            query={"query": "SELECT id FROM cached_table"},
            columns={"id": "String"},
            status=DataWarehouseSavedQuery.Status.COMPLETED,
        )

        cold = Database.create_for(team=self.team, user=self.user, use_cached_sources=True)
        with CaptureQueriesContext(connection) as ctx:
            warm = Database.create_for(team=self.team, user=self.user, use_cached_sources=True)

        # The warm build only recomputes the per-request access-control decision; it never
        # refetches the catalog.
        assert not self._ran_source_fetch_queries(ctx)
        cold_serialized = cold.serialize(HogQLContext(team_id=self.team.pk, database=cold))
        warm_serialized = warm.serialize(HogQLContext(team_id=self.team.pk, database=warm))
        assert warm_serialized.keys() == cold_serialized.keys()
        assert warm.has_table("cached_table")
        assert warm.has_table("cached_view")

    def test_cached_sources_shared_across_users_with_fresh_access_control(self):
        other_user = self._create_user("other-user@posthog.com")
        Database.create_for(team=self.team, user=self.user, use_cached_sources=True)

        with CaptureQueriesContext(connection) as ctx:
            Database.create_for(team=self.team, user=other_user, use_cached_sources=True)

        assert not self._ran_source_fetch_queries(ctx)
        # The catalog is shared, but the second user's access-control decision is computed
        # fresh rather than reused from the user who warmed the cache.
        assert any("organizationmembership" in query["sql"].lower() for query in ctx.captured_queries)

    def test_sources_not_cached_by_default(self):
        Database.create_for(team=self.team, user=self.user, use_cached_sources=True)

        with CaptureQueriesContext(connection) as ctx:
            Database.create_for(team=self.team, user=self.user)

        assert self._ran_source_fetch_queries(ctx)

    def test_cached_sources_bypassed_for_synthetic_users(self):
        Database.create_for(team=self.team, user=SyntheticUser(self.team, "synthetic-1"), use_cached_sources=True)

        with CaptureQueriesContext(connection) as ctx:
            Database.create_for(team=self.team, user=SyntheticUser(self.team, "synthetic-2"), use_cached_sources=True)

        assert self._ran_source_fetch_queries(ctx)

    def test_cached_sources_recompute_warehouse_access_control_flag(self):
        credential = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        DataWarehouseTable.objects.create(
            name="acl_table", team=self.team, columns={"id": "String"}, credential=credential, url_pattern=""
        )

        # Evaluated on the fetch, then re-evaluated once per request (cold and warm alike).
        acl_flag_values = iter([False, False, True])
        with (
            patch(
                "posthog.hogql.database.database.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: (
                    next(acl_flag_values) if key == "hogql-warehouse-access-control" else False
                ),
            ),
            patch.object(Database, "_is_warehouse_table_denied", return_value=True),
        ):
            unenforced = Database.create_for(team=self.team, user=self.user, use_cached_sources=True)
            # Warm cache hit: the enforcement flag must be re-evaluated per request, never
            # served from the cached bundle, so this build sees the flag's new True.
            enforced = Database.create_for(team=self.team, user=self.user, use_cached_sources=True)

        assert unenforced.has_table("acl_table")
        assert not enforced.has_table("acl_table")

    def _configure_revenue_events(self) -> None:
        config = self.team.revenue_analytics_config
        config.events = [REVENUE_ANALYTICS_CONFIG_SAMPLE_EVENT]
        config.save()

    def test_revenue_views_build_only_on_revenue_table_access(self):
        self._configure_revenue_events()
        with patch(
            "products.revenue_analytics.backend.views.orchestrator.build_revenue_views_for_handles",
            wraps=build_revenue_views_for_handles,
        ) as builder:
            database = Database.create_for(team=self.team)
            database.get_table("events")
            assert builder.call_count == 0

            table = database.get_table("revenue_analytics.events.purchase.charge_events_revenue_view")
            assert builder.call_count == 1
            assert isinstance(table, RevenueAnalyticsChargeView)

            # The first access built every deferred view; later lookups reuse them.
            database.get_table("revenue_analytics.events.purchase.mrr_events_revenue_view")
            assert builder.call_count == 1

    def test_deferred_revenue_views_serialize_identically_to_eager(self):
        self._configure_revenue_events()
        with override_instance_config("HOGQL_DEFERRED_REVENUE_VIEWS_ENABLED", False):
            eager = Database.create_for(team=self.team)
        deferred = Database.create_for(team=self.team)

        eager_tables = eager.serialize(HogQLContext(team_id=self.team.pk, database=eager))
        deferred_tables = deferred.serialize(HogQLContext(team_id=self.team.pk, database=deferred))

        assert eager_tables.keys() == deferred_tables.keys()
        view_name = "revenue_analytics.events.purchase.charge_events_revenue_view"
        assert deferred_tables[view_name] == eager_tables[view_name]

    def test_event_modifier_on_revenue_view_gets_id_mappings(self):
        self._configure_revenue_events()
        view_name = "revenue_analytics.events.purchase.charge_events_revenue_view"
        modifiers = create_default_modifiers_for_team(
            self.team,
            modifiers=HogQLQueryModifiers(
                dataWarehouseEventsModifiers=[
                    DataWarehouseEventsModifier(
                        table_name=view_name,
                        id_field="id",
                        timestamp_field="timestamp",
                        distinct_id_field="customer_id",
                    )
                ]
            ),
        )

        deferred_default = Database.create_for(team=self.team, modifiers=modifiers)
        with override_instance_config("HOGQL_DEFERRED_REVENUE_VIEWS_ENABLED", False):
            eager = Database.create_for(team=self.team, modifiers=modifiers)

        deferred_fields = deferred_default.get_table(view_name).fields
        eager_fields = eager.get_table(view_name).fields
        assert "distinct_id" in deferred_fields
        assert "person_id" in deferred_fields
        assert deferred_fields.keys() == eager_fields.keys()

    def test_deferred_revenue_view_build_runs_no_queries(self):
        self._configure_revenue_events()
        # A boolean test-account filter makes filter preparation resolve property types from
        # Postgres; that lookup must happen when handles are fetched, not at resolution time.
        PropertyDefinition.objects.create(
            team=self.team, name="is_internal", type=PropertyDefinition.Type.EVENT, property_type="Boolean"
        )
        self.team.test_account_filters = [
            {"key": "is_internal", "type": "event", "value": ["true"], "operator": "exact"}
        ]
        self.team.save()
        config = self.team.revenue_analytics_config
        config.filter_test_accounts = True
        config.save()

        database = Database.create_for(team=self.team)
        with CaptureQueriesContext(connection) as context:
            table = database.get_table("revenue_analytics.events.purchase.charge_events_revenue_view")

        assert isinstance(table, RevenueAnalyticsChargeView)
        assert len(context.captured_queries) == 0

    def test_partial_serialize_skips_revenue_view_build(self):
        self._configure_revenue_events()
        database = Database.create_for(team=self.team)
        context = HogQLContext(team_id=self.team.pk, database=database)

        with patch(
            "products.revenue_analytics.backend.views.orchestrator.build_revenue_views_for_handles",
            wraps=build_revenue_views_for_handles,
        ) as builder:
            # The sidebar hydrates one table's fields at a time; that request must not build
            # every revenue view only to discard them.
            partial = database.serialize(context, include_only={"events"})
            assert builder.call_count == 0

            full = database.serialize(context)
            assert builder.call_count == 1

        assert "events" in partial
        assert "revenue_analytics.events.purchase.charge_events_revenue_view" in full

    def test_warm_cached_serialize_reuses_prebuilt_revenue_views(self):
        self._configure_revenue_events()
        Database.create_for(team=self.team, user=self.user, use_cached_sources=True)

        with patch(
            "products.revenue_analytics.backend.views.orchestrator.build_revenue_views_for_handles",
            wraps=build_revenue_views_for_handles,
        ) as builder:
            warm = Database.create_for(team=self.team, user=self.user, use_cached_sources=True)
            warm.serialize(HogQLContext(team_id=self.team.pk, database=warm))
        assert builder.call_count == 0

    def test_join_on_deferred_revenue_view_is_wired(self):
        self._configure_revenue_events()
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="event",
            joining_table_name="revenue_analytics.events.purchase.charge_events_revenue_view",
            joining_table_key="id",
            field_name="purchase_charge",
        )

        database = Database.create_for(team=self.team)

        assert "purchase_charge" in database.get_table("events").fields

    def test_cached_revenue_views_do_not_leak_expression_fields_between_users(self):
        other_user = self._create_user("no-expression-access@posthog.com")
        with team_scope(self.team.id, canonical=True):
            DataWarehouseExpression.objects.create(
                team=self.team, table_name="stripe.stub.charges", field_name="secret_expr", expression="1 + 1"
            )
        stub_view = RevenueAnalyticsChargeView(
            id="stub-view",
            name="stripe.stub.charges",
            query="SELECT 'x' AS id",
            fields={"id": StringDatabaseField(name="id")},
            prefix="stub",
        )
        stub_handle = SourceHandle(type="stripe", team=self.team)

        with (
            patch(
                "posthog.hogql.database.database.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: key == "hogql-warehouse-access-control",
            ),
            patch(
                "products.revenue_analytics.backend.views.orchestrator.list_revenue_source_handles",
                return_value=[stub_handle],
            ),
            patch(
                "products.revenue_analytics.backend.views.orchestrator.build_revenue_views_for_handles",
                side_effect=lambda *args, **kwargs: [stub_view.model_copy(deep=True)],
            ),
            patch.object(Database, "_is_warehouse_expression_denied", side_effect=[False, True]),
        ):
            allowed = Database.create_for(team=self.team, user=self.user, use_cached_sources=True)
            denied = Database.create_for(team=self.team, user=other_user, use_cached_sources=True)
            # Inside the patch context: resolving the view on `denied` builds its deferred views,
            # which must go through the patched builder.
            assert allowed.get_table("stripe.stub.charges") is not denied.get_table("stripe.stub.charges")
            assert "secret_expr" in allowed.get_table("stripe.stub.charges").fields
            assert "secret_expr" not in denied.get_table("stripe.stub.charges").fields

    def test_saved_expression_cache_does_not_share_ast_between_databases(self):
        _cached_saved_expression.cache_clear()
        with team_scope(self.team.id, canonical=True):
            DataWarehouseExpression.objects.create(
                team=self.team,
                table_name="events",
                field_name="cached_expression",
                expression="properties.cached_value",
            )

        first_database = Database.create_for(team=self.team)
        first_field = cast(ExpressionField, first_database.get_table("events").fields["cached_expression"])
        assert isinstance(first_field.expr, ast.Field)
        first_field.expr.chain.append("changed")

        second_database = Database.create_for(team=self.team)
        second_field = cast(ExpressionField, second_database.get_table("events").fields["cached_expression"])

        assert isinstance(second_field.expr, ast.Field)
        assert second_field.expr.chain == ["properties", "cached_value"]

    def test_cached_sources_expire_and_pick_up_new_views(self):
        Database.create_for(team=self.team, user=self.user, use_cached_sources=True)
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="view_created_after_warm",
            query={"query": "SELECT event FROM events"},
            columns={"event": "String"},
            status=DataWarehouseSavedQuery.Status.COMPLETED,
        )

        within_ttl = Database.create_for(team=self.team, user=self.user, use_cached_sources=True)
        assert not within_ttl.has_table("view_created_after_warm")

        with patch(
            "posthog.hogql.database.sources_cache._time_source",
            new=lambda: time.monotonic() + SOURCES_CACHE_TTL_SECONDS + 1,
        ):
            after_ttl = Database.create_for(team=self.team, user=self.user, use_cached_sources=True)
        assert after_ttl.has_table("view_created_after_warm")

    def test_materialized_backing_filter_keeps_source_tables_but_hides_backing_tables(self):
        credential = DataWarehouseCredential.objects.create(
            team=self.team, access_key="_accesskey", access_secret="_secret"
        )
        source_table = DataWarehouseTable.objects.create(
            name="stripe_charge",
            team=self.team,
            columns={"id": "String"},
            credential=credential,
            url_pattern="s3://source/stripe_charge/*",
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="charges_view",
            query={"query": "SELECT id FROM stripe_charge"},
            columns={"id": "String"},
            table=source_table,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
        )

        renamed_view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="renamed_view",
            query={"query": "SELECT id FROM stripe_charge"},
            columns={"id": "String"},
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
        )
        backing_table = DataWarehouseTable.objects.create(
            name="old_view_name",
            team=self.team,
            columns={"id": "String"},
            credential=credential,
            url_pattern=renamed_view.url_pattern,
        )
        renamed_view.table = backing_table
        renamed_view.save(update_fields=["table"])

        database = Database.create_for(team=self.team, bypass_warehouse_access_control=True)

        assert database.has_table("stripe_charge")
        assert database.has_table("charges_view")
        assert database.has_table("renamed_view")
        assert not database.has_table("old_view_name")

    @parameterized.expand(
        [("ordinary", "direct_table"), ("models_root", "models"), ("models_nested", "models.revenue")]
    )
    @patch("posthog.hogql.query.sync_execute", return_value=([], []))
    def test_build_from_sources_performs_no_io_for_direct_postgres(self, _case, table_name, patch_execute):
        # Direct-query mode builds a DirectPostgresTable, whose hogql_definition reads the source's
        # job_inputs when no schema option is set on the table. _fetch_sources must hydrate job_inputs in
        # this mode (defer_job_inputs=False) rather than deferring it, so the build phase stays query-free;
        # otherwise the deferred field would lazily reload during build. This guards that branch.
        credential = DataWarehouseCredential.objects.create(
            team=self.team, access_key="_accesskey", access_secret="_secret"
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="direct_source",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"schema": "myschema"},
        )
        # No direct_postgres_schema in options, so hogql_definition falls back to job_inputs["schema"].
        DataWarehouseTable.objects.create(
            name=table_name,
            format="Parquet",
            team=self.team,
            credential=credential,
            external_data_source=source,
            external_data_source_id=source.id,
            url_pattern="s3://test/*",
            columns={"id": {"clickhouse": "Int64", "hogql": "integer"}},
        )

        sources = Database._fetch_sources(team=self.team, connection_id=str(source.id))

        with self.assertNumQueries(0):
            db = Database._build_from_sources(sources)

        direct_table = db.get_table(table_name)
        assert isinstance(direct_table, DirectPostgresTable)
        # The schema came from the source's job_inputs, proving that branch ran during the zero-query build.
        assert direct_table.postgres_schema == "myschema"

    @parameterized.expand([("ordinary", "TPCH_SF1"), ("models_namespace", "models")])
    @patch("posthog.hogql.query.sync_execute", return_value=([], []))
    def test_build_from_sources_resolves_direct_snowflake_case_insensitively(self, _case, schema_name, patch_execute):
        # Snowflake stores object names uppercase but resolves unquoted identifiers case-insensitively.
        # A natural all-lowercase query must resolve to the canonical uppercase table and columns.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="snowflake_source",
            source_type=ExternalDataSourceType.SNOWFLAKE,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"database": "DB", "schema": ""},
        )
        DataWarehouseTable.objects.create(
            name=f"{schema_name}.NATION",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            external_data_source_id=source.id,
            url_pattern="s3://test/*",
            options={
                "direct_snowflake_catalog": "DB",
                "direct_snowflake_schema": schema_name,
                "direct_snowflake_table": "NATION",
            },
            columns={"N_NAME": {"clickhouse": "String", "hogql": "string"}},
        )

        sources = Database._fetch_sources(team=self.team, connection_id=str(source.id))
        db = Database._build_from_sources(sources)

        canonical = db.get_table(f"{schema_name}.NATION")
        assert isinstance(canonical, DirectSnowflakeTable)
        # Any-case table name resolves to the same direct table (Snowflake folds unquoted names).
        for typed_name in (f"{schema_name.lower()}.nation", f"{schema_name.title()}.Nation", f"{schema_name}.nation"):
            resolved = db.get_table(typed_name)
            assert isinstance(resolved, DirectSnowflakeTable), typed_name
        # Columns resolve regardless of case and report their canonical stored name.
        assert canonical.has_field("n_name")
        resolved_field = canonical.get_field("N_Name")
        assert isinstance(resolved_field, DatabaseField)
        assert resolved_field.name == "N_NAME"

    @patch("posthog.hogql.query.sync_execute", return_value=([], []))
    def test_deferred_foreign_keys_wire_for_snowflake_table_named_in_another_case(self, patch_execute):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="snowflake_fk_source",
            source_type=ExternalDataSourceType.SNOWFLAKE,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"database": "DB", "schema": ""},
        )
        customer_table = DataWarehouseTable.objects.create(
            name="TPCH_SF1.CUSTOMER",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            external_data_source_id=source.id,
            url_pattern="s3://test/*",
            options={
                "direct_snowflake_catalog": "DB",
                "direct_snowflake_schema": "TPCH_SF1",
                "direct_snowflake_table": "CUSTOMER",
            },
            columns={"C_CUSTKEY": {"clickhouse": "Int64", "hogql": "integer"}},
        )
        orders_table = DataWarehouseTable.objects.create(
            name="TPCH_SF1.ORDERS",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            external_data_source_id=source.id,
            url_pattern="s3://test/*",
            options={
                "direct_snowflake_catalog": "DB",
                "direct_snowflake_schema": "TPCH_SF1",
                "direct_snowflake_table": "ORDERS",
            },
            columns={
                "O_ORDERKEY": {"clickhouse": "Int64", "hogql": "integer"},
                # Quoted lowercase column, so the join field it produces ("customer") doesn't collide
                # with the column name and the foreign key actually wires.
                "customer_id": {"clickhouse": "Int64", "hogql": "integer"},
            },
        )
        ExternalDataSchema.objects.create(name="TPCH_SF1.CUSTOMER", team=self.team, source=source, table=customer_table)
        ExternalDataSchema.objects.create(
            name="TPCH_SF1.ORDERS",
            team=self.team,
            source=source,
            table=orders_table,
            sync_type_config={
                "schema_metadata": {
                    "foreign_keys": [
                        {"column": "customer_id", "target_table": "CUSTOMER", "target_column": "C_CUSTKEY"}
                    ]
                }
            },
        )

        sources = Database._fetch_sources(team=self.team, connection_id=str(source.id))
        database = Database._build_from_sources(sources)

        # Snowflake folds unquoted names, so a lowercase reference resolves to the canonical table —
        # and must still arm the deferred foreign-key build for the whole graph.
        orders = database.get_table("tpch_sf1.orders")
        assert isinstance(orders.fields.get("customer"), LazyJoin)

    @patch("posthog.hogql.query.sync_execute", return_value=([], []))
    def test_build_from_sources_keeps_non_snowflake_tables_case_sensitive(self, patch_execute):
        # The case-insensitive fallback is opt-in per node, so a non-Snowflake direct table must NOT
        # resolve under a different case.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="pg_source",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"schema": "public"},
        )
        DataWarehouseTable.objects.create(
            name="accounts",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            external_data_source_id=source.id,
            url_pattern="s3://test/*",
            columns={"id": {"clickhouse": "Int64", "hogql": "integer"}},
        )

        sources = Database._fetch_sources(team=self.team, connection_id=str(source.id))
        db = Database._build_from_sources(sources)

        assert db.has_table("accounts")
        assert not db.has_table("ACCOUNTS")

    def _create_dual_mode_postgres_source(self, *, direct_query_enabled: bool = True) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team=self.team,
            source_id="synced_pg_source",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            direct_query_enabled=direct_query_enabled,
            prefix="pg",
            job_inputs={"schema": "public"},
        )

    def _create_dual_mode_schema_row(
        self,
        source: ExternalDataSource,
        name: str,
        *,
        table: DataWarehouseTable | None = None,
        source_schema: str = "public",
        source_table_name: str | None = None,
    ) -> ExternalDataSchema:
        return ExternalDataSchema.objects.create(
            team=self.team,
            name=name,
            source=source,
            table=table,
            should_sync=True,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "integer", "is_nullable": False},
                        {"name": "email", "data_type": "text", "is_nullable": True},
                    ],
                    "source_schema": source_schema,
                    "source_table_name": source_table_name or name.split(".")[-1],
                }
            },
        )

    def test_dual_mode_database_builds_virtual_tables_from_schema_metadata(self):
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="k", access_secret="s")
        source = self._create_dual_mode_postgres_source()
        synced_table = DataWarehouseTable.objects.create(
            name="pg_users",
            format="Parquet",
            team=self.team,
            credential=credential,
            external_data_source=source,
            url_pattern="s3://bucket/users/*",
            columns={"id": {"clickhouse": "Int64", "hogql": "IntegerDatabaseField"}},
        )
        self._create_dual_mode_schema_row(source, "public.users", table=synced_table)
        # Discovered before metadata persistence shipped — no columns to build from.
        ExternalDataSchema.objects.create(
            team=self.team, name="public.legacy", source=source, should_sync=True, sync_type_config={}
        )

        sources = Database._fetch_sources(team=self.team, connection_id=str(source.id))
        # The virtual build must honor the fetch/build split: all I/O happens up front.
        with self.assertNumQueries(0):
            database = Database._build_from_sources(sources)

        virtual_table = database.get_table("public.users")
        assert isinstance(virtual_table, DirectPostgresTable)
        assert virtual_table.postgres_schema == "public"
        assert virtual_table.postgres_table_name == "users"
        assert virtual_table.external_data_source_id == str(source.id)
        id_field = virtual_table.fields["id"]
        assert isinstance(id_field, DatabaseField)
        assert id_field.nullable is False
        email_field = virtual_table.fields["email"]
        assert isinstance(email_field, DatabaseField)
        assert email_field.nullable is True
        assert "properties" in virtual_table.fields
        # The synced S3 copy must not leak into the direct catalog; metadata-less rows are skipped.
        assert not database.has_table("pg_users")
        assert not database.has_table("public.legacy")
        assert database.get_all_table_names() == ["public.users"]

    def test_dual_mode_database_disabled_toggle_yields_empty_catalog(self):
        source = self._create_dual_mode_postgres_source(direct_query_enabled=False)
        self._create_dual_mode_schema_row(source, "public.users")

        database = Database.create_for(team=self.team, connection_id=str(source.id))

        assert not database.has_table("public.users")
        assert database.get_warehouse_table_names() == []

    def test_dual_mode_database_excludes_row_filtered_schemas(self):
        # A synced schema's row_filters restrict which rows sync; the live direct query can't
        # reproduce that filter, so exposing the table would let a user read unsynced rows. It
        # must be absent from both the build catalog and the serialized schema.
        source = self._create_dual_mode_postgres_source()
        self._create_dual_mode_schema_row(source, "public.users")
        filtered = self._create_dual_mode_schema_row(source, "public.orders")
        filtered.row_filters = [{"field": "status", "operator": "exact", "value": "shipped"}]
        filtered.save(update_fields=["row_filters"])

        database = Database.create_for(team=self.team, connection_id=str(source.id))

        assert database.has_table("public.users")
        assert not database.has_table("public.orders")
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))
        assert set(serialized.keys()) == {"public.users"}

    def test_dual_mode_database_builds_mysql_virtual_tables(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="synced_mysql_source",
            source_type=ExternalDataSourceType.MYSQL,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            direct_query_enabled=True,
            prefix="shop",
            job_inputs={"schema": "shop"},
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            name="orders",
            source=source,
            should_sync=True,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": "id", "data_type": "bigint", "is_nullable": False}],
                    "source_schema": "shop",
                    "source_table_name": "orders",
                }
            },
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))

        virtual_table = database.get_table("orders")
        assert isinstance(virtual_table, DirectMySQLTable)
        assert virtual_table.mysql_schema == "shop"
        assert virtual_table.mysql_table_name == "orders"

    def test_dual_mode_database_builds_redshift_virtual_tables(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="synced_redshift_source",
            source_type=ExternalDataSourceType.REDSHIFT,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            direct_query_enabled=True,
            prefix="rs",
            job_inputs={"database": "dev", "schema": "public"},
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            name="public.orders",
            source=source,
            should_sync=True,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": "id", "data_type": "integer", "is_nullable": False}],
                    "source_schema": "public",
                    "source_table_name": "orders",
                }
            },
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))

        virtual_table = database.get_table("public.orders")
        assert isinstance(virtual_table, DirectRedshiftTable)
        assert virtual_table.postgres_schema == "public"
        assert virtual_table.postgres_table_name == "orders"
        assert virtual_table.postgres_catalog == "dev"

    def test_dual_mode_database_resolves_snowflake_case_insensitively(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="synced_snowflake_source",
            source_type=ExternalDataSourceType.SNOWFLAKE,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            direct_query_enabled=True,
            prefix="snow",
            job_inputs={"database": "DB", "schema": ""},
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            name="TPCH_SF1.NATION",
            source=source,
            should_sync=True,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": "N_NAME", "data_type": "text", "is_nullable": False}],
                    "source_schema": "TPCH_SF1",
                    "source_table_name": "NATION",
                }
            },
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))

        canonical = database.get_table("TPCH_SF1.NATION")
        assert isinstance(canonical, DirectSnowflakeTable)
        assert canonical.snowflake_catalog == "DB"
        # Snowflake folds unquoted identifiers, and the model's is_direct_snowflake prop is False
        # for a synced source — this pins the case-insensitive flag keying off source_type instead.
        resolved = database.get_table("tpch_sf1.nation")
        assert isinstance(resolved, DirectSnowflakeTable)

    def test_dual_mode_database_serializes_virtual_tables_from_schema_rows(self):
        source = self._create_dual_mode_postgres_source()
        schema_row = self._create_dual_mode_schema_row(source, "public.users")

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        # Only the virtual entries serialize in dual mode — no posthog/system tables, no S3 rows.
        assert list(serialized.keys()) == ["public.users"]
        entry = serialized["public.users"]
        assert isinstance(entry, DatabaseSchemaDataWarehouseTable)
        assert entry.id == str(schema_row.id)
        assert entry.format is None
        assert entry.url_pattern is None
        assert {"id", "email"} <= set(entry.fields.keys())
        assert entry.schema_ is not None
        assert entry.schema_.id == str(schema_row.id)
        assert entry.source is not None
        assert entry.source.access_method == "warehouse"
        assert entry.source.id == str(source.id)

    def test_dual_mode_database_applies_warehouse_access_control(self):
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="k", access_secret="s")
        source = self._create_dual_mode_postgres_source()
        synced_table = DataWarehouseTable.objects.create(
            name="pg_users",
            format="Parquet",
            team=self.team,
            credential=credential,
            external_data_source=source,
            url_pattern="s3://bucket/users/*",
            columns={"id": {"clickhouse": "Int64", "hogql": "IntegerDatabaseField"}},
        )
        self._create_dual_mode_schema_row(source, "public.users", table=synced_table)
        self._create_dual_mode_schema_row(source, "public.events", source_table_name="events")

        sources = Database._fetch_sources(team=self.team, connection_id=str(source.id))
        sources.is_hogql_warehouse_access_control_enabled = True
        # Userless AC fails closed: any schema row with a backing synced table is denied, and a
        # row without one (nothing to check permission against) is denied too.
        database = Database._build_from_sources(sources)

        assert not database.has_table("public.users")
        assert not database.has_table("public.events")

    def test_dual_mode_strips_introspected_function_passthrough(self):
        # `available_functions` (scalar passthrough, e.g. query_to_xml) and `available_table_functions`
        # (FROM func()) both let a query execute arbitrary SQL on the upstream DB. A synced source runs
        # under warehouse table-level access control, so exposing either would bypass those checks —
        # both must be dropped from the dual-mode context while other metadata is preserved.
        source = self._create_dual_mode_postgres_source()
        source.connection_metadata = {
            "engine": "postgres",
            "database": "db",
            "pgcrypto_schema": "crypto",
            "available_functions": ["query_to_xml"],
            "available_table_functions": ["some_set_returning_fn"],
        }
        source.save(update_fields=["connection_metadata"])

        database = Database.create_for(team=self.team, connection_id=str(source.id))

        assert database._direct_connection_metadata is not None
        assert "available_functions" not in database._direct_connection_metadata
        assert "available_table_functions" not in database._direct_connection_metadata
        assert database._direct_connection_metadata.get("engine") == "postgres"
        assert database._direct_connection_metadata.get("pgcrypto_schema") == "crypto"

    @parameterized.expand([("no_hidden_columns", None, True), ("a_table_hides_columns", ["id"], False)])
    def test_direct_source_introspected_function_passthrough(
        self, _name: str, enabled_columns: list[str] | None, keeps_functions: bool
    ):
        # A DIRECT source is the user's own connected DB (full access by design), so introspected
        # passthrough stays available, unless the column picker hides columns that query_to_xml would read.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="direct_pg_fn_source",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"schema": "public"},
            connection_metadata={
                "engine": "postgres",
                "database": "db",
                "available_functions": ["query_to_xml"],
                "available_table_functions": ["some_set_returning_fn"],
            },
        )

        ExternalDataSchema.objects.create(
            team=self.team, source=source, name="public.users", enabled_columns=enabled_columns, deleted=None
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))

        assert database._direct_connection_metadata is not None
        assert ("available_functions" in database._direct_connection_metadata) is keeps_functions
        assert ("available_table_functions" in database._direct_connection_metadata) is keeps_functions

    @patch("posthog.hogql.query.sync_execute", return_value=([], []))
    def test_build_from_sources_raises_when_modifier_table_has_no_backing_row(self, patch_execute):
        # A dataWarehouseEventsModifier whose table resolves to a node with no backing row must fail
        # loudly (as the eager .latest() did), not silently skip timestamp-field resolution.
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="orphan_view",
            query={"query": "SELECT id FROM events"},
            columns={"id": "String"},
            status=DataWarehouseSavedQuery.Status.COMPLETED,
        )
        modifiers = create_default_modifiers_for_team(
            self.team,
            modifiers=HogQLQueryModifiers(
                dataWarehouseEventsModifiers=[
                    DataWarehouseEventsModifier(
                        table_name="orphan_view",
                        id_field="id",
                        timestamp_field="created_at",
                        distinct_id_field="id",
                    )
                ],
            ),
        )
        sources = Database._fetch_sources(team=self.team, modifiers=modifiers)
        # Simulate the node existing without a backing saved-query row (e.g. a revenue-analytics view).
        sources.event_modifier_saved_queries["orphan_view"] = None

        with self.assertRaises(DataWarehouseSavedQuery.DoesNotExist):
            Database._build_from_sources(sources)

    def test_database_warehouse_joins_on_system_table_are_serialized(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="system.accounts",
            source_table_key="external_id",
            joining_table_name="groups",
            joining_table_key="key",
            field_name="my_join_field",
        )

        db = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, database=db)
        serialized = db.serialize(context, include_only={"system.accounts"})

        assert "system.accounts" in serialized
        assert "my_join_field" in serialized["system.accounts"].fields

    def test_database_warehouse_joins_deleted_join(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="lower(event)",
            joining_table_name="groups",
            joining_table_key="upper(key)",
            field_name="some_field",
            deleted=True,
        )

        db = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        sql = "select some_field.key from events"
        with pytest.raises(ExposedHogQLError):
            prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")

    def test_database_warehouse_joins_other_team(self):
        other_organization = Organization.objects.create(name="some_other_org")
        other_team = Team.objects.create(organization=other_organization)

        DataWarehouseJoin.objects.create(
            team=other_team,
            source_table_name="events",
            source_table_key="lower(event)",
            joining_table_name="groups",
            joining_table_key="upper(key)",
            field_name="some_field",
        )

        db = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        sql = "select some_field.key from events"
        with pytest.raises(ExposedHogQLError):
            prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")

    def test_database_warehouse_joins_bad_key_expression(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="blah_de_blah(event)",
            joining_table_name="groups",
            joining_table_key="upper(key)",
            field_name="some_field",
        )

        Database.create_for(team=self.team)

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_database_warehouse_joins_persons_no_poe(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="properties.email",
            joining_table_name="groups",
            joining_table_key="key",
            field_name="some_field",
        )

        db = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        pdi = cast(LazyJoin, db.get_table("events").fields["pdi"])
        pdi_persons_join = cast(LazyJoin, pdi.resolve_table(context).fields["person"])
        pdi_table = pdi_persons_join.resolve_table(context)

        assert pdi_table.fields["some_field"] is not None

        prepare_and_print_ast(parse_select("select person.some_field.key from events"), context, dialect="clickhouse")

    @parameterized.expand([("persons",), ("posthog.persons",)])
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_database_warehouse_joins_persons_poe_v1(self, source_table_name):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name=source_table_name,
            source_table_key="properties.email",
            joining_table_name="groups",
            joining_table_key="key",
            field_name="some_field",
        )

        db = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        poe = cast(Table, db.get_table("events").fields["poe"])

        assert poe.fields["some_field"] is not None

        prepare_and_print_ast(parse_select("select person.some_field.key from events"), context, dialect="clickhouse")

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=True)
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_database_warehouse_joins_persons_poe_v2(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="properties.email",
            joining_table_name="groups",
            joining_table_key="key",
            field_name="some_field",
        )

        db = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        poe = cast(Table, db.get_table("events").fields["poe"])

        assert poe.fields["some_field"] is not None

        printed, _ = prepare_and_print_ast(
            parse_select("select person.some_field.key from events"), context, dialect="clickhouse"
        )

        self.assertPrintedSqlMatchesSnapshot(printed)

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=True)
    @pytest.mark.usefixtures("unittest_snapshot")
    def test_database_warehouse_joins_persons_poe_v2_source_key_ast_call(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="toString(properties.email)",
            joining_table_name="groups",
            joining_table_key="key",
            field_name="some_field",
        )

        db = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        poe = cast(Table, db.get_table("events").fields["poe"])

        assert poe.fields["some_field"] is not None

        printed, _ = prepare_and_print_ast(
            parse_select("select person.some_field.key from events"), context, dialect="clickhouse"
        )

        self.assertPrintedSqlMatchesSnapshot(printed)

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=True)
    def test_database_warehouse_joins_persons_poe_v2_source_key_nested_ast_call(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="toString(ifNull(properties.email, ''))",
            joining_table_name="groups",
            joining_table_key="key",
            field_name="some_field",
        )

        db = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        poe = cast(Table, db.get_table("events").fields["poe"])

        assert poe.fields["some_field"] is not None

        prepare_and_print_ast(parse_select("select person.some_field.key from events"), context, dialect="clickhouse")

    def test_database_warehouse_joins_on_view(self):
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="event_view",
            query={"query": "SELECT event AS event from events"},
            columns={"event": "String"},
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="event_view",
            source_table_key="event",
            joining_table_name="groups",
            joining_table_key="key",
            field_name="some_field",
        )

        db = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        sql = "select event_view.some_field.key from event_view"
        prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")

        sql = "select some_field.key from event_view"
        prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")

        sql = "select e.some_field.key from event_view as e"
        prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")

    def test_selecting_from_persons_ignores_future_persons(self):
        db = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
            modifiers=create_default_modifiers_for_team(self.team),
        )
        sql = "select id from persons"
        query, _ = prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")
        assert (
            "equals(argMax(person.is_deleted, person.version), 0), less(argMax(toTimeZone(person.created_at, %(hogql_val_0)s), person.version), plus(now64(6, %(hogql_val_1)s), toIntervalDay(1))"
            in query
        ), query

    def test_selecting_persons_from_events_ignores_future_persons(self):
        # disable PoE for the database too: the field layout comes from the
        # database, so a context-only pin prints the team default's SQL
        modifiers = create_default_modifiers_for_team(
            self.team, HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.DISABLED)
        )
        db = Database.create_for(team=self.team, modifiers=modifiers)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
            modifiers=modifiers,
        )
        sql = "select person.id from events"
        query, _ = prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")
        assert (
            "less(argMax(toTimeZone(person.created_at, %(hogql_val_0)s), person.version), plus(now64(6, %(hogql_val_1)s), toIntervalDay(1)))"
            in query
        ), query

    def test_database_credentials_is_not_n_plus_1(self) -> None:
        self._load_revenue_analytics_config()
        for i in range(10):
            # we keep adding credentials and tables, number of queries should be stable
            credentials = DataWarehouseCredential.objects.create(
                access_key=f"blah-{i}", access_secret="blah", team=self.team
            )
            DataWarehouseTable.objects.create(
                name=f"table_{i}",
                format="Parquet",
                team=self.team,
                credential=credentials,
                url_pattern="https://bucket.s3/data/*",
                columns={
                    "id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}
                },
            )

            # +1 vs the pre-bulk-credential baseline: one bulk credential fetch replaces the per-row
            # credential joins (decrypt once per credential, not per table/view).
            # Upper bound +1 for the custom MCP harness lookup.
            with self.assertNumQueries(FuzzyInt(6, 10)):
                Database.create_for(team=self.team)

    # We keep adding sources, credentials and tables, number of queries should be stable
    def test_external_data_source_is_not_n_plus_1(self) -> None:
        # +2 vs the pre-bulk baseline: one bulk source fetch and one bulk credential fetch replace the
        # per-row source/credential joins (hydrate/decrypt once each, not per table).
        num_queries = FuzzyInt(7, 13)
        self._load_revenue_analytics_config()

        for i in range(10):
            source = ExternalDataSource.objects.create(
                team=self.team,
                source_id=f"source_id_{i}",
                connection_id=f"connection_id_{i}",
                status=ExternalDataSource.Status.COMPLETED,
                source_type=ExternalDataSourceType.STRIPE,
            )
            credentials = DataWarehouseCredential.objects.create(
                access_key=f"blah-{i}", access_secret="blah", team=self.team
            )
            warehouse_table = DataWarehouseTable.objects.create(
                name=f"table_{i}",
                format="Parquet",
                team=self.team,
                external_data_source=source,
                external_data_source_id=source.id,
                credential=credentials,
                url_pattern="https://bucket.s3/data/*",
                columns={
                    "id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}
                },
            )
            ExternalDataSchema.objects.create(
                team=self.team,
                name=f"table_{i}",
                source=source,
                table=warehouse_table,
                should_sync=True,
                last_synced_at="2024-01-01",
            )

            with self.assertNumQueries(num_queries):
                Database.create_for(team=self.team)

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_database_warehouse_joins_persons_poe_old_properties(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="properties.email",
            joining_table_name="groups",
            joining_table_key="key",
            field_name="some_field",
        )

        db = Database.create_for(team=self.team)

        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        person_on_event_table = cast(LazyJoin, db.get_table("events").fields["person"])
        assert "some_field" in person_on_event_table.join_table.fields.keys()  # type: ignore

        prepare_and_print_ast(parse_select("select person.some_field.key from events"), context, dialect="clickhouse")

    def test_database_warehouse_person_id_field_with_events_join(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        DataWarehouseTable.objects.create(
            name="warehouse_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="s3://test/*",
            columns={"id": "String", "user_id": "String", "timestamp": "DateTime64(3, 'UTC')"},
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="warehouse_table",
            source_table_key="user_id",
            joining_table_name="events",
            joining_table_key="distinct_id",
            field_name="events_data",
        )
        modifiers = HogQLQueryModifiers(
            dataWarehouseEventsModifiers=[
                DataWarehouseEventsModifier(
                    table_name="warehouse_table",
                    id_field="id",
                    timestamp_field="timestamp",
                    distinct_id_field="user_id",
                )
            ]
        )
        db = Database.create_for(team=self.team, modifiers=modifiers)

        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        actual_table = db.get_table("warehouse_table")
        person_id_field = actual_table.fields.get("person_id")

        assert isinstance(person_id_field, FieldTraverser)
        assert person_id_field.chain == ["events_data", "person_id"]

        prepare_and_print_ast(parse_select("SELECT person_id FROM warehouse_table"), context, dialect="clickhouse")

    def test_data_warehouse_events_modifier_remaps_timestamp_over_existing_column(self):
        # A warehouse table can have its own DateTime column literally named `timestamp` (e.g. an
        # ingestion timestamp) while the series is configured to use a different event-time column.
        # The configured timestamp_field must win: `timestamp` should resolve to the configured column,
        # not the table's own `timestamp`, so queries don't silently bucket/filter on the wrong column.
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        DataWarehouseTable.objects.create(
            name="decoy_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="s3://test/*",
            columns={
                "id": "String",
                "event_time": "DateTime64(3, 'UTC')",
                "timestamp": "DateTime64(3, 'UTC')",
            },
        )
        modifiers = HogQLQueryModifiers(
            dataWarehouseEventsModifiers=[
                DataWarehouseEventsModifier(
                    table_name="decoy_table",
                    id_field="id",
                    timestamp_field="event_time",
                    distinct_id_field="id",
                )
            ]
        )

        db = Database.create_for(team=self.team, modifiers=modifiers)

        timestamp_field = db.get_table("decoy_table").fields["timestamp"]
        assert isinstance(timestamp_field, ExpressionField)
        assert isinstance(timestamp_field.expr, ast.Field)
        assert timestamp_field.expr.chain == ["event_time"]

    def test_data_warehouse_events_modifier_keeps_existing_timestamp_column_when_configured(self):
        # When the configured timestamp_field is `timestamp` itself, the table's own DateTime column
        # should be used directly rather than wrapped in a remapping expression.
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        DataWarehouseTable.objects.create(
            name="native_timestamp_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="s3://test/*",
            columns={"id": "String", "timestamp": "DateTime64(3, 'UTC')"},
        )
        modifiers = HogQLQueryModifiers(
            dataWarehouseEventsModifiers=[
                DataWarehouseEventsModifier(
                    table_name="native_timestamp_table",
                    id_field="id",
                    timestamp_field="timestamp",
                    distinct_id_field="id",
                )
            ]
        )

        db = Database.create_for(team=self.team, modifiers=modifiers)

        timestamp_field = db.get_table("native_timestamp_table").fields["timestamp"]
        assert isinstance(timestamp_field, DateTimeDatabaseField)

    @parameterized.expand(
        [
            ("id", "real_id"),
            ("distinct_id", "real_distinct_id"),
        ]
    )
    def test_data_warehouse_events_modifier_remaps_identity_field_over_existing_column(
        self, virtual_field: str, configured_column: str
    ):
        # A warehouse table can have its own column literally named `id` / `distinct_id` while the
        # series is configured to use a different column. The configured `id_field` / `distinct_id_field`
        # must win, so the virtual field resolves to the configured column rather than the table's own
        # decoy column (which would otherwise be selected silently).
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        DataWarehouseTable.objects.create(
            name="decoy_identity_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="s3://test/*",
            columns={
                "real_id": "String",
                "real_distinct_id": "String",
                "id": "String",
                "distinct_id": "String",
                "created_at": "DateTime64(3, 'UTC')",
            },
        )
        modifiers = HogQLQueryModifiers(
            dataWarehouseEventsModifiers=[
                DataWarehouseEventsModifier(
                    table_name="decoy_identity_table",
                    id_field="real_id",
                    distinct_id_field="real_distinct_id",
                    timestamp_field="created_at",
                )
            ]
        )

        db = Database.create_for(team=self.team, modifiers=modifiers)

        field = db.get_table("decoy_identity_table").fields[virtual_field]
        assert isinstance(field, ExpressionField)
        assert isinstance(field.expr, ast.Field)
        assert field.expr.chain == [configured_column]

    @parameterized.expand(
        [
            ("id",),
            ("distinct_id",),
        ]
    )
    def test_data_warehouse_events_modifier_keeps_existing_identity_column_when_configured(self, virtual_field: str):
        # When the configured field name equals the virtual field name, the table's own column is used
        # directly rather than wrapped in a remapping expression.
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        DataWarehouseTable.objects.create(
            name="native_identity_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="s3://test/*",
            columns={
                "id": "String",
                "distinct_id": "String",
                "created_at": "DateTime64(3, 'UTC')",
            },
        )
        modifiers = HogQLQueryModifiers(
            dataWarehouseEventsModifiers=[
                DataWarehouseEventsModifier(
                    table_name="native_identity_table",
                    id_field="id",
                    distinct_id_field="distinct_id",
                    timestamp_field="created_at",
                )
            ]
        )

        db = Database.create_for(team=self.team, modifiers=modifiers)

        field = db.get_table("native_identity_table").fields[virtual_field]
        # StringDatabaseField implies the column was not wrapped in a remapping ExpressionField
        assert isinstance(field, StringDatabaseField)

    def test_data_warehouse_events_modifier_keeps_existing_person_id_column(self):
        # Unlike id/distinct_id/timestamp, person_id has no configured field on the modifier to remap
        # from, and a native `person_id` column is treated as authoritative (e.g. an already-resolved
        # person UUID). It must win over the distinct_id-derived fallback rather than being overridden.
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        DataWarehouseTable.objects.create(
            name="native_person_id_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="s3://test/*",
            columns={
                "id": "String",
                "user_id": "String",
                "person_id": "String",
                "created_at": "DateTime64(3, 'UTC')",
            },
        )
        modifiers = HogQLQueryModifiers(
            dataWarehouseEventsModifiers=[
                DataWarehouseEventsModifier(
                    table_name="native_person_id_table",
                    id_field="id",
                    distinct_id_field="user_id",
                    timestamp_field="created_at",
                )
            ]
        )

        db = Database.create_for(team=self.team, modifiers=modifiers)

        person_id_field = db.get_table("native_person_id_table").fields["person_id"]
        # StringDatabaseField implies the column was not wrapped in a remapping ExpressionField
        assert isinstance(person_id_field, StringDatabaseField)

    def test_data_warehouse_events_modifiers_with_dot_notation(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            source_type=ExternalDataSourceType.STRIPE,
        )
        DataWarehouseTable.objects.create(
            name="stripe_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="s3://test/*",
            columns={"id": "String", "customer_id": "String", "created": "DateTime64(3, 'UTC')"},
        )

        # Table should be accessible via dot notation (stripe.table)
        modifiers = HogQLQueryModifiers(
            dataWarehouseEventsModifiers=[
                DataWarehouseEventsModifier(
                    table_name="stripe.table",
                    id_field="id",
                    timestamp_field="created",
                    distinct_id_field="customer_id",
                )
            ]
        )

        db = Database.create_for(team=self.team, modifiers=modifiers)

        stripe_table = db.get_table("stripe.table")
        assert isinstance(stripe_table, Table)

        # Ensure the correct table was retrieved by checking the original table name in dot notation mapping
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        # Doesn't throw
        prepare_and_print_ast(
            parse_select("SELECT id, timestamp, distinct_id FROM stripe.table"), context, dialect="clickhouse"
        )

    @parameterized.expand(
        [
            ("self_managed", False),
            ("external_source", True),
        ]
    )
    def test_data_warehouse_events_modifiers_when_view_and_table_share_a_name(
        self, _name: str, use_external_source: bool
    ):
        shared_name = "analytics_search_history"

        warehouse_table_kwargs: dict[str, Any] = {}
        if use_external_source:
            credentials = DataWarehouseCredential.objects.create(
                access_key="test_key", access_secret="test_secret", team=self.team
            )
            source = ExternalDataSource.objects.create(
                team=self.team,
                source_id="source_id",
                source_type=ExternalDataSourceType.STRIPE,
            )
            warehouse_table_kwargs = {
                "credential": credentials,
                "external_data_source": source,
            }

        DataWarehouseTable.objects.create(
            name=shared_name,
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            team=self.team,
            url_pattern=f"s3://test/{shared_name}",
            queryable_folder=f"{shared_name}__query_1776789614",
            columns={
                "email": "Nullable(String)",
                "user_name": "Nullable(String)",
                "created_at": "Nullable(DateTime64(6))",
                "search_count": "Nullable(Float64)",
                "search_source": "Nullable(String)",
            },
            **warehouse_table_kwargs,
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=shared_name,
            query={"query": "SELECT 1 AS ignored_value", "kind": "HogQLQuery"},
            columns={"ignored_value": "UInt8"},
        )

        modifiers = HogQLQueryModifiers(
            dataWarehouseEventsModifiers=[
                DataWarehouseEventsModifier(
                    table_name=shared_name,
                    id_field="user_name",
                    timestamp_field="created_at",
                    distinct_id_field="user_name",
                )
            ]
        )

        db = Database.create_for(team=self.team, modifiers=modifiers)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        actual_table = db.get_table(shared_name)

        assert isinstance(actual_table, Table)
        assert isinstance(actual_table.fields.get("id"), ExpressionField)
        assert isinstance(actual_table.fields.get("timestamp"), ExpressionField)
        assert isinstance(actual_table.fields.get("distinct_id"), ExpressionField)
        assert isinstance(actual_table.fields.get("person_id"), ExpressionField)

        prepare_and_print_ast(
            parse_select(f"SELECT id, timestamp, distinct_id, person_id FROM {shared_name}"),
            context,
            dialect="clickhouse",
        )

    def test_direct_postgres_table_supports_properties_virtual_table(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
        )
        DataWarehouseTable.objects.create(
            name="direct_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            external_data_source_id=source.id,
            url_pattern="s3://test/*",
            columns={"id": {"clickhouse": "Int64", "hogql": "integer"}},
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        direct_table = database.get_table("direct_table")

        assert isinstance(direct_table, Table)
        assert "properties" in direct_table.fields

    def test_global_database_skips_loading_direct_query_tables(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        direct_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="direct_source_id",
            connection_id="direct_connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        warehouse_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="warehouse_source_id",
            connection_id="warehouse_connection_id",
            source_type=ExternalDataSourceType.STRIPE,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            prefix="stripe",
        )
        direct_table = DataWarehouseTable.objects.create(
            name="posthog_activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=direct_source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True}},
        )
        warehouse_table = DataWarehouseTable.objects.create(
            name="stripe_customers",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=warehouse_source,
            url_pattern="s3://test/*",
            columns={"id": {"hogql": "string", "clickhouse": "String", "schema_valid": True}},
        )

        with patch(
            "posthog.hogql.database.database._preload_active_external_data_schemas",
            wraps=_preload_active_external_data_schemas,
        ) as preload_mock:
            Database.create_for(team=self.team)

        loaded_table_ids = {table.id for table in preload_mock.call_args.args[0]}

        assert warehouse_table.id in loaded_table_ids
        assert direct_table.id not in loaded_table_ids

    def test_direct_database_only_loads_requested_connection_tables(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        first_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="first_source_id",
            connection_id="first_connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="first",
        )
        second_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="second_source_id",
            connection_id="second_connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="second",
        )
        first_table = DataWarehouseTable.objects.create(
            name="first_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=first_source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True}},
        )
        DataWarehouseTable.objects.create(
            name="second_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=second_source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True}},
        )

        with patch(
            "posthog.hogql.database.database._preload_active_external_data_schemas",
            wraps=_preload_active_external_data_schemas,
        ) as preload_mock:
            Database.create_for(team=self.team, connection_id=str(first_source.id))

        loaded_tables = preload_mock.call_args.args[0]

        assert [table.id for table in loaded_tables] == [first_table.id]

    @parameterized.expand([("not_preloaded", False, True), ("preloaded_without_hidden_columns", True, False)])
    def test_direct_table_column_restriction_fails_closed(self, _name: str, preload: bool, expected: bool):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="restriction_source_id",
            connection_id="restriction_connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"schema": "public"},
        )
        table = DataWarehouseTable.objects.create(
            name="orders",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "schema_valid": True}},
        )
        ExternalDataSchema.objects.create(team=self.team, source=source, name="orders", table=table)
        if preload:
            _preload_active_external_data_schemas([table])

        definition = table.hogql_definition()

        assert isinstance(definition, DirectSQLTable)
        assert definition.column_restricted is expected

    def test_adds_foreign_key_joins_for_direct_postgres_tables(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        team_table = DataWarehouseTable.objects.create(
            name="posthog_team",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "name": {"hogql": "string", "clickhouse": "String", "schema_valid": True},
            },
        )
        activitylog_table = DataWarehouseTable.objects.create(
            name="posthog_activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "team_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
            },
        )

        ExternalDataSchema.objects.create(name="posthog_team", team=self.team, source=source, table=team_table)
        ExternalDataSchema.objects.create(
            name="posthog_activitylog",
            team=self.team,
            source=source,
            table=activitylog_table,
            sync_type_config={
                "schema_metadata": {
                    "foreign_keys": [
                        {
                            "column": "team_id",
                            "target_table": "posthog_team",
                            "target_column": "id",
                        }
                    ]
                }
            },
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        activitylog = database.get_table("posthog_activitylog")
        team = database.get_table("posthog_team")

        assert isinstance(activitylog.fields.get("team"), LazyJoin)
        assert isinstance(team.fields.get("posthog_activitylogs"), LazyJoin)

    def test_direct_postgres_foreign_key_joins_ignore_deleted_schemas(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        team_table = DataWarehouseTable.objects.create(
            name="posthog_team",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True}},
        )
        activitylog_table = DataWarehouseTable.objects.create(
            name="posthog_activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "actor_key": {"hogql": "string", "clickhouse": "String", "schema_valid": True},
            },
        )

        ExternalDataSchema.objects.create(name="posthog_team", team=self.team, source=source, table=team_table)
        ExternalDataSchema.objects.create(
            name="posthog_activitylog",
            team=self.team,
            source=source,
            table=activitylog_table,
            deleted=True,
            sync_type_config={
                "schema_metadata": {
                    "foreign_keys": [
                        {
                            "column": "actor_key",
                            "target_table": "posthog_team",
                            "target_column": "name",
                        }
                    ]
                }
            },
        )
        ExternalDataSchema.objects.create(
            name="posthog_activitylog",
            team=self.team,
            source=source,
            table=activitylog_table,
            sync_type_config={"schema_metadata": {"foreign_keys": []}},
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        activitylog = database.get_table("posthog_activitylog")

        assert activitylog.fields.get("team") is None

    def test_direct_postgres_foreign_key_joins_do_not_leak_to_posthog_tables(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        activitylog_table = DataWarehouseTable.objects.create(
            name="posthog_activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "person_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
            },
        )

        ExternalDataSchema.objects.create(
            name="posthog_activitylog",
            team=self.team,
            source=source,
            table=activitylog_table,
        )

        database = Database.create_for(team=self.team)
        persons = database.get_table("persons")

        assert not database.has_table("postgres.ph3.posthog_activitylog")
        assert persons.fields.get("posthog_activitylogs") is None

    def test_direct_postgres_foreign_key_joins_do_not_resolve_global_targets_in_direct_mode(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        activitylog_table = DataWarehouseTable.objects.create(
            name="posthog_activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "person_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
            },
        )

        ExternalDataSchema.objects.create(
            name="posthog_activitylog",
            team=self.team,
            source=source,
            table=activitylog_table,
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        activitylog = database.get_table("posthog_activitylog")

        assert activitylog.fields.get("person") is None

    def test_direct_postgres_foreign_key_uses_table_names_only(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="public",
        )
        customer_table = DataWarehouseTable.objects.create(
            name="customers",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "email": {"hogql": "string", "clickhouse": "String", "schema_valid": True},
            },
        )
        order_table = DataWarehouseTable.objects.create(
            name="orders",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "customer_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
            },
        )

        ExternalDataSchema.objects.create(name="customers", team=self.team, source=source, table=customer_table)
        ExternalDataSchema.objects.create(name="orders", team=self.team, source=source, table=order_table)

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        orders = database.get_table("orders")
        customers = database.get_table("customers")

        assert isinstance(orders.fields.get("customer"), LazyJoin)
        assert isinstance(customers.fields.get("orders"), LazyJoin)

    def test_direct_postgres_inferred_foreign_key_uses_matching_column_and_skips_self_reference(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ducklake_demo_finance",
        )
        invoice_table = DataWarehouseTable.objects.create(
            name="ducklake_demo_finance.invoices",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "invoice_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "customer_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "invoice_date": {"hogql": "date", "clickhouse": "Date", "schema_valid": True},
            },
        )
        payment_table = DataWarehouseTable.objects.create(
            name="ducklake_demo_finance.payments",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "payment_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "invoice_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "paid_at": {"hogql": "datetime", "clickhouse": "DateTime", "schema_valid": True},
            },
        )

        ExternalDataSchema.objects.create(
            name="ducklake_demo_finance.invoices", team=self.team, source=source, table=invoice_table
        )
        ExternalDataSchema.objects.create(
            name="ducklake_demo_finance.payments", team=self.team, source=source, table=payment_table
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        payments = database.get_table("ducklake_demo_finance.payments")
        invoices = database.get_table("ducklake_demo_finance.invoices")

        invoice_join = cast(LazyJoin, payments.fields.get("invoice"))

        assert invoice_join.from_field == ["invoice_id"]
        assert invoice_join.to_field == ["invoice_id"]
        assert invoices.fields.get("invoice") is None

        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=database)

        prepare_and_print_ast(
            parse_select("SELECT invoice.invoice_id FROM ducklake_demo_finance.payments"),
            context,
            dialect="postgres",
        )

        with pytest.raises(ExposedHogQLError):
            prepare_and_print_ast(
                parse_select("SELECT invoice.invoice_id FROM ducklake_demo_finance.invoices"),
                context,
                dialect="postgres",
            )

    def test_direct_postgres_foreign_key_join_allows_user_traversal(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        user_table = DataWarehouseTable.objects.create(
            name="posthog_user",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "email": {"hogql": "string", "clickhouse": "String", "schema_valid": True},
            },
        )
        team_table = DataWarehouseTable.objects.create(
            name="posthog_team",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "user_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
            },
        )

        ExternalDataSchema.objects.create(name="posthog_user", team=self.team, source=source, table=user_table)
        ExternalDataSchema.objects.create(
            name="posthog_team",
            team=self.team,
            source=source,
            table=team_table,
            sync_type_config={
                "schema_metadata": {
                    "foreign_keys": [
                        {
                            "column": "user_id",
                            "target_table": "posthog_user",
                            "target_column": "id",
                        }
                    ]
                }
            },
        )

        db = Database.create_for(team=self.team, connection_id=str(source.id))
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=db)

        prepare_and_print_ast(parse_select("SELECT t.user.email FROM posthog_team t"), context, dialect="postgres")

    def test_adds_foreign_key_joins_for_non_direct_postgres_tables(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            prefix="ph3",
        )
        team_table = DataWarehouseTable.objects.create(
            name="posthog_team",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="s3://test/*",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "name": {"hogql": "string", "clickhouse": "String", "schema_valid": True},
            },
        )
        activitylog_table = DataWarehouseTable.objects.create(
            name="posthog_activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="s3://test/*",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "team_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
            },
        )

        ExternalDataSchema.objects.create(name="posthog_team", team=self.team, source=source, table=team_table)
        ExternalDataSchema.objects.create(
            name="posthog_activitylog",
            team=self.team,
            source=source,
            table=activitylog_table,
            sync_type_config={
                "schema_metadata": {
                    "foreign_keys": [
                        {
                            "column": "team_id",
                            "target_table": "posthog_team",
                            "target_column": "id",
                        }
                    ]
                }
            },
        )

        database = Database.create_for(team=self.team)
        activitylog = database.get_table("postgres.ph3.posthog_activitylog")
        team = database.get_table("postgres.ph3.posthog_team")

        assert isinstance(activitylog.fields.get("team"), LazyJoin)
        assert isinstance(team.fields.get("posthog_activitylogs"), LazyJoin)

    def test_postgres_foreign_keys_are_deferred_until_a_warehouse_table_is_accessed(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            prefix="ph3",
        )
        team_table = DataWarehouseTable.objects.create(
            name="posthog_team",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="s3://test/*",
            columns={"id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True}},
        )
        activitylog_table = DataWarehouseTable.objects.create(
            name="posthog_activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="s3://test/*",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "team_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
            },
        )
        ExternalDataSchema.objects.create(name="posthog_team", team=self.team, source=source, table=team_table)
        ExternalDataSchema.objects.create(
            name="posthog_activitylog",
            team=self.team,
            source=source,
            table=activitylog_table,
            sync_type_config={
                "schema_metadata": {
                    "foreign_keys": [{"column": "team_id", "target_table": "posthog_team", "target_column": "id"}]
                }
            },
        )

        database = Database.create_for(team=self.team)

        # Reading through the tree directly does not resolve via get_table, so it never arms the build.
        activitylog_before = database.get_table_node("postgres.ph3.posthog_activitylog").get()
        assert isinstance(activitylog_before, Table)
        assert activitylog_before.fields.get("team") is None

        # Accessing a core (non-warehouse) table must not pay for warehouse foreign keys.
        database.get_table("events")
        activitylog_after_events = database.get_table_node("postgres.ph3.posthog_activitylog").get()
        assert isinstance(activitylog_after_events, Table)
        assert activitylog_after_events.fields.get("team") is None

        # A query that shares this catalog may be iterating a table's fields while the build wires its joins.
        fields_walk = iter(activitylog_after_events.fields.items())
        next(fields_walk)

        # The first warehouse-table access wires the whole graph — forward and reverse joins.
        activitylog = database.get_table("postgres.ph3.posthog_activitylog")
        list(fields_walk)
        assert isinstance(activitylog.fields.get("team"), LazyJoin)
        assert isinstance(database.get_table("postgres.ph3.posthog_team").fields.get("posthog_activitylogs"), LazyJoin)

    def test_deferred_foreign_keys_do_not_replace_event_modifier_field_mappings(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            prefix="ph3",
        )
        team_table = DataWarehouseTable.objects.create(
            name="posthog_team",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="s3://test/*",
            columns={"id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True}},
        )
        activitylog_table = DataWarehouseTable.objects.create(
            name="posthog_activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="s3://test/*",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "row_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "team_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "timestamp": {"hogql": "datetime", "clickhouse": "DateTime64(6, 'UTC')", "schema_valid": True},
            },
        )
        ExternalDataSchema.objects.create(name="posthog_team", team=self.team, source=source, table=team_table)
        # A foreign key on `id` collides with the event-modifier `id` mapping; the `team_id` one does not.
        ExternalDataSchema.objects.create(
            name="posthog_activitylog",
            team=self.team,
            source=source,
            table=activitylog_table,
            sync_type_config={
                "schema_metadata": {
                    "foreign_keys": [
                        {"column": "id", "target_table": "posthog_team", "target_column": "id"},
                        {"column": "team_id", "target_table": "posthog_team", "target_column": "id"},
                    ]
                }
            },
        )

        modifiers = create_default_modifiers_for_team(
            self.team,
            modifiers=HogQLQueryModifiers(
                dataWarehouseEventsModifiers=[
                    DataWarehouseEventsModifier(
                        table_name="postgres.ph3.posthog_activitylog",
                        id_field="row_id",
                        timestamp_field="timestamp",
                        distinct_id_field="distinct_id",
                    )
                ],
            ),
        )

        database = Database.create_for(team=self.team, modifiers=modifiers)
        activitylog = database.get_table("postgres.ph3.posthog_activitylog")

        # The modifier's `id` mapping wins over the colliding foreign key, as it did in the eager path.
        assert isinstance(activitylog.fields.get("id"), ExpressionField)
        # The non-colliding foreign key still wired, proving the deferred build actually ran.
        assert isinstance(activitylog.fields.get("team"), LazyJoin)

    def _postgres_warehouse_source_with_foreign_key(self, *, foreign_keys: list[dict[str, str]]) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            prefix="ph3",
        )
        team_table = DataWarehouseTable.objects.create(
            name="posthog_team",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="s3://test/*",
            columns={"id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True}},
        )
        activitylog_table = DataWarehouseTable.objects.create(
            name="posthog_activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="s3://test/*",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "team_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
            },
        )
        ExternalDataSchema.objects.create(name="posthog_team", team=self.team, source=source, table=team_table)
        ExternalDataSchema.objects.create(
            name="posthog_activitylog",
            team=self.team,
            source=source,
            table=activitylog_table,
            sync_type_config={"schema_metadata": {"foreign_keys": foreign_keys}},
        )

    @parameterized.expand(
        [
            ("events", "events"),
            ("events", ["posthog", "events"]),
            ("posthog.events", "events"),
            ("posthog.events", ["posthog", "events"]),
        ]
    )
    def test_deferred_foreign_keys_wire_for_a_table_reached_through_a_data_warehouse_join(
        self, join_source_table_name, source_table
    ):
        self._postgres_warehouse_source_with_foreign_key(
            foreign_keys=[{"column": "team_id", "target_table": "posthog_team", "target_column": "id"}]
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name=join_source_table_name,
            source_table_key="event",
            joining_table_name="postgres.ph3.posthog_activitylog",
            joining_table_key="id",
            field_name="activitylog",
        )

        database = Database.create_for(team=self.team)

        # The join holds the warehouse table as an object, so resolving through it never calls
        # get_table on the warehouse name. Accessing the join's source table has to arm the build.
        join_field = database.get_table(source_table).fields["activitylog"]
        assert isinstance(join_field, LazyJoin)
        joined = join_field.resolve_table(HogQLContext(team_id=self.team.pk, database=database))
        assert isinstance(joined.fields.get("team"), LazyJoin)

    def test_deferred_foreign_keys_replace_a_colliding_saved_expression(self):
        self._postgres_warehouse_source_with_foreign_key(
            foreign_keys=[{"column": "team_id", "target_table": "posthog_team", "target_column": "id"}]
        )
        with team_scope(self.team.id, canonical=True):
            DataWarehouseExpression.objects.create(
                team=self.team,
                table_name="postgres.ph3.posthog_activitylog",
                field_name="team",
                expression="team_id",
            )

        database = Database.create_for(team=self.team)

        # The eager path wired foreign keys first, so the expression was skipped as a shadowing name.
        # Deferring flips the order, so the join still has to reclaim the field.
        activitylog = database.get_table("postgres.ph3.posthog_activitylog")
        assert isinstance(activitylog.fields.get("team"), LazyJoin)

    def test_serialize_direct_postgres_skips_foreign_key_join_when_target_table_is_missing(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        only_table = DataWarehouseTable.objects.create(
            name="activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "session_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
            },
        )

        ExternalDataSchema.objects.create(
            name="activitylog",
            team=self.team,
            source=source,
            table=only_table,
            sync_type_config={
                "schema_metadata": {
                    "foreign_keys": [
                        {
                            "column": "session_id",
                            "target_table": "sessions",
                            "target_column": "id",
                        }
                    ]
                }
            },
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert "activitylog" in serialized

    def test_direct_postgres_foreign_keys_ignore_invalid_metadata(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        broken_table = DataWarehouseTable.objects.create(
            name="posthog_activitylog",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={
                "id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
                "person_id": {"hogql": "integer", "clickhouse": "Int64", "schema_valid": True},
            },
        )

        ExternalDataSchema.objects.create(
            name="posthog_activitylog",
            team=self.team,
            source=source,
            table=broken_table,
            sync_type_config={
                "schema_metadata": {
                    "foreign_keys": [
                        1,
                        {"column": 2, "target_table": "posthog_user", "target_column": "id"},
                        {"column": "person(", "target_table": "posthog_user", "target_column": "id"},
                    ]
                }
            },
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert "posthog_activitylog" in serialized
        assert database.get_table("posthog_activitylog").fields.get("person") is None

    def test_serialize_direct_postgres_table_is_hidden_without_connection(self) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        synced_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="synced_source",
            connection_id="synced_connection",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            prefix="",
        )
        synced_table = DataWarehouseTable.objects.create(
            name="orders",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=synced_source,
            url_pattern="s3://synthetic/orders/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        direct_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="direct_source",
            connection_id="direct_connection",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="managed",
        )
        DataWarehouseTable.objects.create(
            name="postgres.orders",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=direct_source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

        database = Database.create_for(team=self.team)
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert database.has_table("postgres.orders")
        assert "postgres.orders" in database.get_warehouse_table_names()
        assert cast(DatabaseSchemaDataWarehouseTable, serialized["postgres.orders"]).id == str(synced_table.id)

    def test_serialize_direct_postgres_table_uses_table_name_in_direct_mode(self) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        DataWarehouseTable.objects.create(
            name="analytics_platform_preaggregationjob",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert database.has_table("analytics_platform_preaggregationjob")
        assert database.has_table("numbers")
        assert not database.has_table("events")
        assert "analytics_platform_preaggregationjob" in serialized
        assert "events" not in serialized

    def test_serialize_direct_postgres_reserved_table_names_override_posthog_tables(self) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        DataWarehouseTable.objects.create(
            name="events",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        DataWarehouseTable.objects.create(
            name="persons",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"email": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert database.has_table("events")
        assert database.has_table("persons")
        assert set(serialized["events"].fields.keys()) == {"id"}
        assert set(serialized["persons"].fields.keys()) == {"email"}

    def test_direct_postgres_reserved_table_names_do_not_hide_posthog_tables_without_connection(self) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        DataWarehouseTable.objects.create(
            name="events",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        DataWarehouseTable.objects.create(
            name="persons",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"email": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

        database = Database.create_for(team=self.team)
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert database.has_table("events")
        assert database.has_table("persons")
        assert isinstance(serialized["events"], DatabaseSchemaPostHogTable)
        assert isinstance(serialized["persons"], DatabaseSchemaPostHogTable)

    def test_serialize_direct_postgres_direct_mode_skips_disabled_tables_without_errors(self) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        enabled_table = DataWarehouseTable.objects.create(
            name="enabled_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        disabled_table = DataWarehouseTable.objects.create(
            name="disabled_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        ExternalDataSchema.objects.create(
            name="enabled_table", team=self.team, source=source, table=enabled_table, should_sync=True
        )
        ExternalDataSchema.objects.create(
            name="disabled_table",
            team=self.team,
            source=source,
            table=disabled_table,
            should_sync=False,
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert "enabled_table" in serialized
        assert "disabled_table" not in serialized
        assert database.get_serialization_errors() == {}

    def test_direct_postgres_direct_mode_includes_tables_materialized_from_views(self) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="materialized_table",
            query={"kind": "HogQLQuery", "query": "SELECT event FROM events"},
        )
        DataWarehouseTable.objects.create(
            name="materialized_table",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        serialized = database.serialize(HogQLContext(team_id=self.team.pk, database=database))

        assert database.has_table("materialized_table")
        assert "materialized_table" in serialized

    def test_deleted_direct_postgres_schema_does_not_reenable_table(self) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        table = DataWarehouseTable.objects.create(
            name="posthog_dashboard",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        ExternalDataSchema.objects.create(
            name="posthog_dashboard",
            team=self.team,
            source=source,
            table=table,
            deleted=True,
            should_sync=True,
        )
        ExternalDataSchema.objects.create(
            name="posthog_dashboard",
            team=self.team,
            source=source,
            table=table,
            should_sync=False,
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))

        assert not database.has_table("posthog_dashboard")

    def test_get_all_table_names_hides_direct_postgres_names_without_connection(self) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        DataWarehouseTable.objects.create(
            name="analytics_platform_preaggregationjob",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

        database = Database.create_for(team=self.team)
        all_table_names = database.get_all_table_names()

        assert "analytics_platform_preaggregationjob" not in all_table_names

    def test_get_all_table_names_uses_table_names_in_direct_mode(self) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="ph3",
        )
        DataWarehouseTable.objects.create(
            name="analytics_platform_preaggregationjob",
            format="Parquet",
            team=self.team,
            credential=credentials,
            external_data_source=source,
            url_pattern="direct://postgres",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

        database = Database.create_for(team=self.team, connection_id=str(source.id))
        all_table_names = database.get_all_table_names()

        assert "analytics_platform_preaggregationjob" in all_table_names
        assert "events" not in all_table_names

    def test_get_all_table_names_ignores_missing_warehouse_tables(self) -> None:
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )
        DataWarehouseTable.objects.create(
            name="customers",
            format="Parquet",
            team=self.team,
            credential=credentials,
            url_pattern="s3://test/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )

        database = Database.create_for(team=self.team)
        database._warehouse_table_names.append("missing_table")

        all_table_names = database.get_all_table_names()

        assert "customers" in all_table_names
        assert "missing_table" not in all_table_names

    def test_database_warehouse_resolve_field_through_linear_joins_basic_join(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )

        DataWarehouseTable.objects.create(
            team=self.team,
            name="subscriptions",
            columns={
                "id": "String",
                "created_at": "DateTime64(3, 'UTC')",
                "customer_id": "String",
            },
            credential=credentials,
            url_pattern="s3://test/*",
            format=DataWarehouseTable.TableFormat.Parquet,
        )

        DataWarehouseTable.objects.create(
            team=self.team,
            name="customers",
            columns={
                "id": "String",
                "email": "String",
            },
            credential=credentials,
            url_pattern="s3://test/*",
            format=DataWarehouseTable.TableFormat.Parquet,
        )

        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="subscriptions",
            source_table_key="customer_id",
            joining_table_name="customers",
            joining_table_key="id",
            field_name="customer",
        )

        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="customers",
            source_table_key="email",
            joining_table_name="events",
            joining_table_key="person.properties.email",
            field_name="events",
        )

        db = Database.create_for(team=self.team)

        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        prepare_and_print_ast(
            parse_select("SELECT customer.events.distinct_id FROM subscriptions"), context, dialect="clickhouse"
        )

    def test_database_warehouse_resolve_field_through_nested_joins_basic_join(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )

        DataWarehouseTable.objects.create(
            team=self.team,
            name="subscriptions",
            columns={
                "id": "String",
                "created_at": "DateTime64(3, 'UTC')",
                "customer_id": "String",
            },
            credential=credentials,
            url_pattern="s3://test/*",
            format=DataWarehouseTable.TableFormat.Parquet,
        )

        DataWarehouseTable.objects.create(
            team=self.team,
            name="customers",
            columns={
                "id": "String",
                "email": "String",
            },
            credential=credentials,
            url_pattern="s3://test/*",
            format=DataWarehouseTable.TableFormat.Parquet,
        )

        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="subscriptions",
            source_table_key="customer_id",
            joining_table_name="customers",
            joining_table_key="id",
            field_name="customer",
        )

        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="subscriptions",
            source_table_key="customer.email",
            joining_table_name="events",
            joining_table_key="person.properties.email",
            field_name="events",
        )

        db = Database.create_for(team=self.team)

        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        prepare_and_print_ast(
            parse_select("SELECT events.distinct_id FROM subscriptions"), context, dialect="clickhouse"
        )

    def test_database_warehouse_resolve_field_through_nested_joins_experiments_optimized_events_join(self):
        credentials = DataWarehouseCredential.objects.create(
            access_key="test_key", access_secret="test_secret", team=self.team
        )

        DataWarehouseTable.objects.create(
            team=self.team,
            name="subscriptions",
            columns={
                "id": "String",
                "created_at": "DateTime64(3, 'UTC')",
                "customer_id": "String",
            },
            credential=credentials,
            url_pattern="s3://test/*",
            format=DataWarehouseTable.TableFormat.Parquet,
        )

        DataWarehouseTable.objects.create(
            team=self.team,
            name="customers",
            columns={
                "id": "String",
                "email": "String",
            },
            credential=credentials,
            url_pattern="s3://test/*",
            format=DataWarehouseTable.TableFormat.Parquet,
        )

        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="subscriptions",
            source_table_key="customer_id",
            joining_table_name="customers",
            joining_table_key="id",
            field_name="customer",
        )

        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="subscriptions",
            source_table_key="customer.email",
            joining_table_name="events",
            joining_table_key="person.properties.email",
            field_name="events",
            configuration={"experiments_optimized": True, "experiments_timestamp_key": "created_at"},
        )

        db = Database.create_for(team=self.team)

        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=db,
        )

        prepare_and_print_ast(
            parse_select("SELECT events.distinct_id FROM subscriptions"), context, dialect="clickhouse"
        )

    def test_team_id_on_all_tables(self):
        db = Database.create_for(team=self.team)

        table_names = db.tables.resolve_all_table_names()
        for table_name in table_names:
            table = db.get_table(table_name)
            assert table is not None
            assert isinstance(table, Table)
            if isinstance(table, LazyTable | DANGEROUS_NoTeamIdCheckTable):
                continue
            assert "team_id" in table.fields, f"Table {table_name} must have a team_id column"

    def test_no_new_posthog_tables(self):
        existing_posthog_table_names = [
            "events",
            "groups",
            "persons",
            "person_distinct_ids",
            "person_distinct_id_overrides",
            "error_tracking_issue_fingerprint_overrides",
            "session_replay_events",
            "cohort_people",
            "static_cohort_people",
            "precalculated_events",
            "precalculated_person_properties",
            "log_entries",
            "query_log",
            "app_metrics",
            "console_logs_log_entries",
            "batch_export_log_entries",
            "sessions",
            "heatmaps",
            "exchange_rate",
            "document_embeddings",
            "pg_embeddings",
            "logs",
            "log_attributes",
            "logs_kafka_metrics",
            "web_stats_dimensional_preaggregated",
            "web_bounces_dimensional_preaggregated",
            "preaggregation_results",
            "experiment_exposures_preaggregated",
            "experiment_metric_events_preaggregated",
            "persons_revenue_analytics",
            "groups_revenue_analytics",
            "raw_session_replay_events",
            "raw_person_distinct_ids",
            "raw_persons",
            "raw_groups",
            "raw_cohort_people",
            "raw_person_distinct_id_overrides",
            "raw_error_tracking_issue_fingerprint_overrides",
            "raw_error_tracking_fingerprint_issue_state",
            "raw_sessions",
            "raw_sessions_v3",
            "raw_query_log",
            "raw_document_embeddings",
            "document_embeddings_text_embedding_3_small_1536",
            "document_embeddings_text_embedding_3_large_3072",
        ]

        current_tables = ROOT_TABLES__DO_NOT_ADD_ANY_MORE.keys()
        for table_name in current_tables:
            assert table_name in existing_posthog_table_names, (
                f"Table {table_name} should not be added to ROOT_TABLES__DO_NOT_ADD_ANY_MORE. Add the table to the `posthog` TableNode"
            )

    def test_posthog_qualified_table_names_are_resolvable(self):
        database = Database.create_for(team=self.team)

        for table_name in ROOT_TABLES__DO_NOT_ADD_ANY_MORE.keys():
            qualified_name = f"posthog.{table_name}"
            assert database.has_table(qualified_name), f"Table {qualified_name} should be resolvable"

            assert database.get_table(qualified_name) is database.get_table(table_name), (
                f"Table {qualified_name} should be the same table as {table_name}"
            )

    def test_saved_expression_on_posthog_qualified_sessions_survives_the_session_table_version(self):
        with team_scope(self.team.id, canonical=True):
            DataWarehouseExpression.objects.create(
                team=self.team, table_name="posthog.sessions", field_name="qualified_expr", expression="1 + 1"
            )

        database = Database.create_for(
            team=self.team, modifiers=HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V2)
        )

        assert "qualified_expr" in database.get_table("posthog.sessions").fields

    def test_posthog_qualified_table_names_resolve_in_select(self):
        database = Database.create_for(team=self.team)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=database,
            modifiers=create_default_modifiers_for_team(self.team),
        )

        prepare_and_print_ast(parse_select("select * from posthog.events"), context, dialect="clickhouse")

    def test_views_under_a_table_and_its_posthog_qualified_name_stay_separate(self):
        for name, value in (("events.summary", 1), ("posthog.events.summary", 2)):
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=name,
                query={"query": f"SELECT {value} AS value"},
                columns={"value": "Int64"},
            )

        database = Database.create_for(team=self.team)

        for name, expected in (
            ("events.summary", "SELECT 1 AS value"),
            ("posthog.events.summary", "SELECT 2 AS value"),
        ):
            view = database.get_table(name)
            assert isinstance(view, SavedQuery)
            assert str(view.query) == expected

    def _print_with_v2_sessions(self, query: str) -> str:
        modifiers = HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V2)
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=Database.create_for(team=self.team, modifiers=modifiers),
            modifiers=modifiers,
        )
        sql, _ = prepare_and_print_ast(parse_select(query), context, dialect="clickhouse")
        return sql

    @parameterized.expand(
        [
            ("events", "uuid", False),
            ("persons", "id", False),
            ("persons", "id", True),
            ("groups", "key", False),
            ("groups", "key", True),
            ("sessions", "session_id", False),
            ("sessions", "session_id", True),
        ]
    )
    def test_join_of_a_table_to_its_posthog_qualified_name_compares_both_sides(
        self, table_name, column, qualified_first
    ):
        first, second = (
            (f"posthog.{table_name}", table_name) if qualified_first else (table_name, f"posthog.{table_name}")
        )

        sql = self._print_with_v2_sessions(
            f"SELECT count() FROM {first} JOIN {second} ON {table_name}.{column} = posthog.{table_name}.{column}"
        )

        assert f"ON equals({table_name}.{column}, posthog__{table_name}.{column})" in sql

    def test_join_of_posthog_qualified_events_to_events_asks_for_an_alias(self):
        with pytest.raises(QueryError, match="Give one of them an alias"):
            self._print_with_v2_sessions(
                "SELECT count() FROM posthog.events JOIN events ON events.uuid = posthog.events.uuid"
            )

    def test_database_serialization_handles_invalid_sources_gracefully(self):
        """Test that serialization continues even with sources that have invalid prefixes."""
        # Create a valid source
        valid_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="valid_source_id",
            connection_id="valid_connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix="valid_prefix",
        )
        valid_credentials = DataWarehouseCredential.objects.create(
            access_key="valid_key", access_secret="valid_secret", team=self.team
        )
        valid_table = DataWarehouseTable.objects.create(
            name="valid_prefixstripe_customers",
            format="Parquet",
            team=self.team,
            external_data_source=valid_source,
            credential=valid_credentials,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            name="customers",
            source=valid_source,
            table=valid_table,
            should_sync=True,
            last_synced_at="2024-01-01",
        )

        # Create an invalid source with characters that break HogQL identifier rules
        # Note: Stage 1 validation prevents creating new sources like this, but this tests
        # that serialization is resilient to existing invalid sources
        invalid_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="invalid_source_id",
            connection_id="invalid_connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix="invalid@prefix",  # Invalid character @
        )
        invalid_credentials = DataWarehouseCredential.objects.create(
            access_key="invalid_key", access_secret="invalid_secret", team=self.team
        )
        invalid_table = DataWarehouseTable.objects.create(
            name="invalid@prefixstripe_invoices",
            format="Parquet",
            team=self.team,
            external_data_source=invalid_source,
            credential=invalid_credentials,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            name="invoices",
            source=invalid_source,
            table=invalid_table,
            should_sync=True,
            last_synced_at="2024-01-01",
        )

        # Serialize database - should not crash
        database = Database.create_for(team=self.team)
        context = HogQLContext(team_id=self.team.pk, database=database)
        serialized = database.serialize(context)

        # Should have tables from valid source
        assert serialized is not None
        valid_table_found = any("valid_prefix" in table_key for table_key in serialized.keys())
        assert valid_table_found, "Valid source tables should be serialized"

        # Note: The invalid source may still appear in serialized output because the @ character
        # doesn't cause get_table() to throw an exception - it just creates a malformed key.
        # The important behavior we're testing is that serialization completes without crashing,
        # allowing valid sources to work. Errors from actually using the invalid key are caught
        # when queries try to resolve it.

    @parameterized.expand(
        [
            (
                "warehouse_source_with_prefix",
                ExternalDataSource.AccessMethod.WAREHOUSE,
                "Postgres",
                "ph3",
                "ph3_postgres_analytics_platform_preaggregationjob",
                "postgres.ph3.analytics_platform_preaggregationjob",
            ),
            (
                "warehouse_source_without_prefix",
                ExternalDataSource.AccessMethod.WAREHOUSE,
                "Postgres",
                None,
                "postgres_analytics_platform_preaggregationjob",
                "postgres.analytics_platform_preaggregationjob",
            ),
            (
                "warehouse_source_with_leading_underscore_prefix",
                ExternalDataSource.AccessMethod.WAREHOUSE,
                "Postgres",
                "_ph3",
                "_ph3postgres_analytics_platform_preaggregationjob",
                "postgres.ph3.analytics_platform_preaggregationjob",
            ),
            (
                "direct_source_canonical_with_prefix",
                ExternalDataSource.AccessMethod.DIRECT,
                "Postgres",
                "ph3",
                "analytics_platform_preaggregationjob",
                "analytics_platform_preaggregationjob",
            ),
            (
                "direct_source_canonical_without_prefix",
                ExternalDataSource.AccessMethod.DIRECT,
                "Postgres",
                None,
                "analytics_platform_preaggregationjob",
                "analytics_platform_preaggregationjob",
            ),
        ]
    )
    def test_get_data_warehouse_table_name(
        self,
        _name: str,
        access_method: str,
        source_type: str,
        prefix: str | None,
        table_name: str,
        expected: str,
    ) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=source_type,
            prefix=prefix,
            access_method=access_method,
        )

        assert get_data_warehouse_table_name(source, table_name) == expected

    def test_warehouse_join_on_persons_with_empty_columns_mid_sync(self):
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="key", access_secret="secret")
        DataWarehouseTable.objects.create(
            team=self.team,
            name="farm_size_table",
            columns={},
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="properties.email",
            joining_table_name="farm_size_table",
            joining_table_key="user_email",
            field_name="farm_size",
        )

        database = Database.create_for(team=self.team)
        persons = database.get_table("persons")

        assert "farm_size" in persons.fields
        assert isinstance(persons.fields["farm_size"], LazyJoin)

        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=database)
        with pytest.raises(ExposedHogQLError):
            prepare_and_print_ast(
                parse_select("select person.farm_size.size_range from events"),
                context,
                dialect="clickhouse",
            )

    def test_warehouse_join_on_persons_with_partial_columns_mid_sync(self):
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="key", access_secret="secret")
        DataWarehouseTable.objects.create(
            team=self.team,
            name="farm_size_table",
            columns={
                "user_email": {"clickhouse": "String", "hogql": "StringDatabaseField"},
            },
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="properties.email",
            joining_table_name="farm_size_table",
            joining_table_key="user_email",
            field_name="farm_size",
        )

        database = Database.create_for(team=self.team)
        context = HogQLContext(team_id=self.team.pk, enable_select_queries=True, database=database)

        prepare_and_print_ast(
            parse_select("select person.farm_size.user_email from events"),
            context,
            dialect="clickhouse",
        )

        with pytest.raises(ExposedHogQLError):
            prepare_and_print_ast(
                parse_select("select person.farm_size.size_range from events"),
                context,
                dialect="clickhouse",
            )

    def test_warehouse_join_skipped_when_joining_table_missing(self):
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="properties.email",
            joining_table_name="nonexistent_table",
            joining_table_key="email",
            field_name="ext_data",
        )

        database = Database.create_for(team=self.team)
        persons = database.get_table("persons")
        assert "ext_data" not in persons.fields

    def test_create_for_with_synthetic_user_skips_user_rbac(self):
        from posthog.auth import ProjectSecretAPIKeyUser
        from posthog.models.project_secret_api_key import ProjectSecretAPIKey

        psak = ProjectSecretAPIKey.objects.create(
            team=self.team,
            label="rbac-shortcircuit",
            secure_value="sha256$" + "f" * 64,
            scopes=["endpoint:read"],
        )
        synthetic_user = ProjectSecretAPIKeyUser(psak)

        captured: dict = {}

        def spy(
            team: Team,
            user: User | SyntheticUser | SharedLinkUser | None,
            user_access_control: UserAccessControl | None = None,
            allowed_system_tables: Collection[str] | None = None,
        ) -> tuple[UserAccessControl | None, set[str]]:
            result = _compute_system_table_access_decision(team, user, user_access_control, allowed_system_tables)
            captured["result"] = result
            return result

        with patch(
            "posthog.hogql.database.database._compute_system_table_access_decision", side_effect=spy
        ) as decision:
            Database.create_for(team=self.team, user=synthetic_user)

        decision.assert_called_once()
        user_access_control, denied = captured["result"]
        # No per-user access control, but the endpoint:read scope keeps the endpoint-scoped
        # system tables; other scoped tables (e.g. feature_flags) stay hidden.
        assert user_access_control is None
        assert "data_modeling_endpoints" not in denied
        assert "data_modeling_endpoint_versions" not in denied
        assert "feature_flags" in denied

    def test_create_for_with_real_user_uses_user_rbac(self):
        captured: dict = {}

        def spy(
            team: Team,
            user: User | SyntheticUser | SharedLinkUser | None,
            user_access_control: UserAccessControl | None = None,
            allowed_system_tables: Collection[str] | None = None,
        ) -> tuple[UserAccessControl | None, set[str]]:
            result = _compute_system_table_access_decision(team, user, user_access_control, allowed_system_tables)
            captured["result"] = result
            return result

        with patch(
            "posthog.hogql.database.database._compute_system_table_access_decision", side_effect=spy
        ) as decision:
            Database.create_for(team=self.team, user=self.user)

        decision.assert_called_once()
        user_access_control, _denied = captured["result"]
        # A real user gets per-user access control computed rather than the anonymous all-deny path.
        assert user_access_control is not None

    @parameterized.expand(
        [
            ("member", OrganizationMembership.Level.MEMBER, None, False),
            ("organization_admin", OrganizationMembership.Level.ADMIN, None, True),
            ("delegated_viewer", OrganizationMembership.Level.MEMBER, "viewer", True),
        ]
    )
    def test_data_deletion_requests_system_table_visibility(
        self,
        _name: str,
        membership_level: "OrganizationMembership.Level",
        delegated_level: str | None,
        expected_visible: bool,
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = membership_level
        self.organization_membership.save()
        if delegated_level:
            AccessControl.objects.create(
                team=self.team,
                resource="data_deletion",
                access_level=delegated_level,
                organization_member=self.organization_membership,
            )

        database = Database.create_for(team=self.team, user=self.user)

        assert ("system.data_deletion_requests" in database.get_system_table_names()) is expected_visible
        if expected_visible:
            database.get_table("system.data_deletion_requests")
        else:
            with pytest.raises(TableAccessDeniedError):
                database.get_table("system.data_deletion_requests")

    def _access(self) -> UserAccessControl:
        return UserAccessControl(user=self.user, team=self.team)

    def test_a_sharing_scope_does_not_share_a_users_build_made_without_an_access_snapshot(self) -> None:
        with sharing_databases(SharedDatabases()):
            first = Database.create_for(team=self.team, user=self.user)
            second = Database.create_for(team=self.team, user=self.user)

        assert first is not second

    def test_a_sharing_scope_stops_sharing_when_the_kill_switch_turns_off_mid_batch(self) -> None:
        enabled = [True]
        with sharing_databases(SharedDatabases(enabled=lambda: enabled[0])):
            first = Database.create_for(team=self.team, user=self.user, user_access_control=self._access())
            enabled[0] = False
            after_off = Database.create_for(team=self.team, user=self.user, user_access_control=self._access())

        assert after_off is not first

    @parameterized.expand(
        [
            ("same_inputs", {}, True),
            (
                "persons_on_events_mode",
                {"personsOnEventsMode": PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED},
                False,
            ),
            ("session_table_version", {"sessionTableVersion": SessionTableVersion.V3}, False),
            ("new_events_schema", {"useNewEventsSchema": True}, False),
        ]
    )
    def test_a_sharing_scope_reuses_a_database_only_for_the_same_schema_modifiers(
        self, _name: str, changed: dict[str, Any], shared: bool
    ) -> None:
        base = HogQLQueryModifiers(
            personsOnEventsMode=PersonsOnEventsMode.DISABLED, sessionTableVersion=SessionTableVersion.V2
        )

        with sharing_databases(SharedDatabases()):
            first = Database.create_for(
                team=self.team, user=self.user, user_access_control=self._access(), modifiers=base
            )
            second = Database.create_for(
                team=self.team,
                user=self.user,
                user_access_control=self._access(),
                modifiers=base.model_copy(update=changed),
            )

        assert (first is second) is shared

    def test_a_sharing_scope_still_rejects_a_team_id_that_does_not_match_the_team(self) -> None:
        other_team = Team.objects.create(organization=self.organization)

        with sharing_databases(SharedDatabases()):
            Database.create_for(team=self.team, user=self.user, user_access_control=self._access())
            with pytest.raises(ValueError):
                Database.create_for(
                    team_id=other_team.pk, team=self.team, user=self.user, user_access_control=self._access()
                )

    @parameterized.expand(
        [
            ("resource_denied", [], {"resource": "insight", "access_level": "none"}),
            ("object_blocked", [], {"resource": "insight", "resource_id": "1", "access_level": "none"}),
            (
                # The resource is already denied, so the grant changes only the allowlist.
                "object_allowlisted",
                [{"resource": "insight", "access_level": "none"}],
                {"resource": "insight", "resource_id": "1", "access_level": "viewer"},
            ),
            (
                # A table grant that overrides its source's denial changes neither the blocked nor allowlisted ids.
                "child_grant_under_a_blocked_source",
                [{"resource": "external_data_source", "resource_id": "1", "access_level": "none"}],
                {"resource": "warehouse_table", "resource_id": "2", "access_level": "viewer"},
            ),
        ]
    )
    def test_a_sharing_scope_rebuilds_a_database_when_the_users_access_changes(
        self, _name: str, before_rows: list[dict[str, Any]], change: dict[str, Any]
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        for row in before_rows:
            AccessControl.objects.create(team=self.team, organization_member=self.organization_membership, **row)

        with sharing_databases(SharedDatabases()):
            before = Database.create_for(team=self.team, user=self.user, user_access_control=self._access())
            AccessControl.objects.create(team=self.team, organization_member=self.organization_membership, **change)
            after = Database.create_for(team=self.team, user=self.user, user_access_control=self._access())

        assert after is not before

    @parameterized.expand(
        [
            ("enforcement_turns_on", [False, False]),
            # The key reads the flag as on and the build reads it as off, so the build must not be stored.
            ("build_reads_the_flag_differently_from_the_key", [True, False]),
        ]
    )
    def test_a_sharing_scope_rebuilds_a_database_when_warehouse_access_control_turns_on(
        self, _name: str, first_reads: list[bool]
    ) -> None:
        flag = "posthog.hogql.database.database._evaluate_warehouse_access_control_flag"

        with sharing_databases(SharedDatabases()):
            with patch(flag, side_effect=first_reads):
                unenforced = Database.create_for(team=self.team, user=self.user, user_access_control=self._access())
            with patch(flag, return_value=True):
                enforced = Database.create_for(team=self.team, user=self.user, user_access_control=self._access())

        assert enforced is not unenforced

    def test_a_sharing_scope_rebuilds_a_database_past_its_age_so_revoked_access_applies(self) -> None:
        with sharing_databases(SharedDatabases(max_age_seconds=30)):
            with patch("posthog.hogql.database.request_scope.monotonic", side_effect=[0, 10, 40, 40, 40]):
                first = Database.create_for(team=self.team, user=self.user, user_access_control=self._access())
                assert Database.create_for(team=self.team, user=self.user, user_access_control=self._access()) is first
                assert (
                    Database.create_for(team=self.team, user=self.user, user_access_control=self._access()) is not first
                )

    @parameterized.expand([("root", False), ("nested_merge", True)])
    def test_a_shared_database_survives_a_table_added_while_another_query_walks_it(
        self, _name: str, nested: bool
    ) -> None:
        with sharing_databases(SharedDatabases()):
            database = Database.create_for(team=self.team, user=self.user, user_access_control=self._access())
        walked = (
            next(node for node in database.tables.children.values() if node.children) if nested else database.tables
        )
        walk = iter(walked.children.items())
        next(walk)

        added = TableNode(name="added_mid_walk", hidden=True)
        # A nested add goes through the merge path that deferred revenue views use to graft into an existing node.
        database.tables.add_child(TableNode(name=walked.name, children={added.name: added}) if nested else added)

        list(walk)
        assert added.name in walked.children

    def test_a_sharing_scope_stops_keeping_databases_past_its_limit(self) -> None:
        modifiers = [
            HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V2),
            HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V3),
        ]

        with sharing_databases(SharedDatabases(max_databases=1)):
            kept, over_limit = (
                Database.create_for(team=self.team, user=self.user, user_access_control=self._access(), modifiers=m)
                for m in modifiers
            )
            assert (
                Database.create_for(
                    team=self.team, user=self.user, user_access_control=self._access(), modifiers=modifiers[0]
                )
                is kept
            )
            assert (
                Database.create_for(
                    team=self.team, user=self.user, user_access_control=self._access(), modifiers=modifiers[1]
                )
                is not over_limit
            )

    @parameterized.expand([("member", False), ("member_with_preloaded_access_control", True)])
    def test_a_sharing_scope_keeps_an_admins_tables_from_a_member(self, _name: str, preload: bool) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        member = self._create_user("member@posthog.com", level=OrganizationMembership.Level.MEMBER)

        with sharing_databases(SharedDatabases()):
            admin_database = Database.create_for(team=self.team, user=self.user)
            member_database = Database.create_for(
                team=self.team,
                user=member,
                user_access_control=UserAccessControl(user=member, team=self.team) if preload else None,
            )

        assert "system.data_deletion_requests" in admin_database.get_system_table_names()
        assert "system.data_deletion_requests" not in member_database.get_system_table_names()
        with pytest.raises(TableAccessDeniedError):
            member_database.get_table("system.data_deletion_requests")

    @parameterized.expand(
        [
            ("managed_root", "models", DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET, True),
            ("authored_root", "models", DataWarehouseSavedQuery.Origin.DATA_WAREHOUSE, True),
            ("managed_nested", "models.revenue", DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET, True),
            ("endpoint_nested", "models.revenue", DataWarehouseSavedQuery.Origin.ENDPOINT, True),
            ("authored_nested", "models.revenue", DataWarehouseSavedQuery.Origin.DATA_WAREHOUSE, True),
            ("legacy_authored_nested", "models.revenue", None, True),
            ("ordinary_prefix", "models_v2", DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET, True),
        ]
    )
    def test_models_namespace_preserves_legacy_saved_queries(
        self, _case: str, name: str, origin: str | None, expected_visible: bool
    ) -> None:
        DataWarehouseSavedQuery.objects.bulk_create(
            [
                DataWarehouseSavedQuery(
                    team=self.team,
                    name=name,
                    origin=origin,
                    query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
                )
            ]
        )

        database = Database.create_for(team=self.team)

        assert database.has_table(name) is expected_visible
        assert (name in database.get_view_names()) is expected_visible

    @parameterized.expand(
        [("root", "models", True), ("nested", "models.revenue", True), ("ordinary_prefix", "models_v2", True)]
    )
    def test_models_namespace_preserves_legacy_warehouse_tables(
        self, _case: str, name: str, expected_visible: bool
    ) -> None:
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="k", access_secret="s")
        DataWarehouseTable.objects.bulk_create(
            [
                DataWarehouseTable(
                    name=name,
                    format="Parquet",
                    team=self.team,
                    credential=credential,
                    url_pattern="s3://example/*",
                    columns={
                        "id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}
                    },
                )
            ]
        )

        database = Database.create_for(team=self.team)

        assert database.has_table([name]) is expected_visible
        assert (name in database.get_warehouse_table_names()) is expected_visible

    def test_existing_saved_query_cannot_fill_denied_system_table_name(self) -> None:
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="system.accounts",
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
        )

        database = Database.create_for(team=self.team)

        with pytest.raises(TableAccessDeniedError):
            database.get_table("system.accounts")

    def test_userless_system_table_allowlist_is_exact(self) -> None:
        database = Database.create_for(
            team=self.team,
            allowed_system_tables=frozenset({"accounts"}),
        )

        assert "system.accounts" in database.get_system_table_names()
        assert "system.feature_flags" not in database.get_system_table_names()
        with pytest.raises(TableAccessDeniedError):
            database.get_table("system.feature_flags")

    @parameterized.expand(
        [
            ("qualified", "system.accounts"),
            ("unscoped", "_account_tagged_items"),
            ("unknown", "not_a_system_table"),
        ]
    )
    def test_system_table_allowlist_rejects_invalid_names(self, _name: str, table_name: str) -> None:
        with pytest.raises(ValueError, match="exact bare names of scoped system tables"):
            Database.create_for(
                team=self.team,
                allowed_system_tables=frozenset({table_name}),
            )

    def test_system_table_allowlist_rejects_real_users(self) -> None:
        with pytest.raises(ValueError, match="restricted to userless database creation"):
            Database.create_for(
                team=self.team,
                user=self.user,
                allowed_system_tables=frozenset({"accounts"}),
            )

    def test_system_table_allowlist_does_not_override_cloud_entitlements(self) -> None:
        self.organization.available_product_features = []
        self.organization.save()

        with self.is_cloud(True):
            database = Database.create_for(
                team=self.team,
                allowed_system_tables=frozenset({"activity_logs"}),
            )

        assert "system.activity_logs" not in database.get_system_table_names()
        with pytest.raises(TableAccessDeniedError):
            database.get_table("system.activity_logs")

    @parameterized.expand(
        [
            # Admin/owner cases matter most: they short-circuit RBAC, so an entitlement check placed
            # only in the per-resource loop would let them keep querying a table the org can't buy.
            ("cloud_unentitled_admin", True, False, OrganizationMembership.Level.ADMIN, False),
            ("cloud_unentitled_owner", True, False, OrganizationMembership.Level.OWNER, False),
            ("cloud_unentitled_member", True, False, OrganizationMembership.Level.MEMBER, False),
            ("cloud_entitled_admin", True, True, OrganizationMembership.Level.ADMIN, True),
            ("self_hosted_unentitled_admin", False, False, OrganizationMembership.Level.ADMIN, True),
        ]
    )
    def test_entitlement_gated_system_table_visibility(
        self,
        _name: str,
        cloud: bool,
        entitled: bool,
        level: "OrganizationMembership.Level",
        expected_visible: bool,
    ):
        self.organization.available_product_features = (
            [{"key": AvailableFeature.AUDIT_LOGS, "name": AvailableFeature.AUDIT_LOGS}] if entitled else []
        )
        self.organization.save()
        self.organization_membership.level = level
        self.organization_membership.save()

        with self.is_cloud(cloud):
            database = Database.create_for(team=self.team, user=self.user)

        assert ("system.activity_logs" in database.get_system_table_names()) is expected_visible


class TestCachedTeamFlag(TestCase):
    def setUp(self):
        _TEAM_FLAG_CACHE.clear()

    def tearDown(self):
        _TEAM_FLAG_CACHE.clear()

    @patch("posthog.models.instance_setting.get_instance_setting", return_value=30)
    def test_evaluates_once_within_ttl_and_isolates_teams(self, _get_setting):
        team_a = cast(Team, SimpleNamespace(uuid="team-a-uuid"))
        team_b = cast(Team, SimpleNamespace(uuid="team-b-uuid"))
        evaluate = Mock(side_effect=[True, False])

        assert _cached_team_flag("managed-viewsets", team_a, evaluate) is True
        assert _cached_team_flag("managed-viewsets", team_a, evaluate) is True
        assert evaluate.call_count == 1

        # A different team must not see team A's cached decision.
        assert _cached_team_flag("managed-viewsets", team_b, evaluate) is False
        assert evaluate.call_count == 2

    @patch("posthog.models.instance_setting.get_instance_setting", return_value=0)
    def test_zero_ttl_disables_caching(self, _get_setting):
        team = cast(Team, SimpleNamespace(uuid="team-uuid"))
        evaluate = Mock(return_value=True)

        _cached_team_flag("managed-viewsets", team, evaluate)
        _cached_team_flag("managed-viewsets", team, evaluate)
        assert evaluate.call_count == 2

    @patch("posthog.models.instance_setting.get_instance_setting", return_value=30)
    def test_flags_outside_the_allowlist_are_never_cached(self, _get_setting):
        team = cast(Team, SimpleNamespace(uuid="team-uuid"))
        evaluate = Mock(return_value=True)

        _cached_team_flag("hogql-warehouse-access-control", team, evaluate)
        _cached_team_flag("hogql-warehouse-access-control", team, evaluate)
        assert evaluate.call_count == 2
        assert _TEAM_FLAG_CACHE == {}

    @patch("posthog.models.instance_setting.get_instance_setting", return_value="")
    def test_unparseable_ttl_disables_caching_instead_of_raising(self, _get_setting):
        team = cast(Team, SimpleNamespace(uuid="team-uuid"))

        assert _cached_team_flag("managed-viewsets", team, Mock(return_value=True)) is True

    @patch("posthog.models.instance_setting.get_instance_setting", return_value=30)
    def test_cap_sweeps_expired_entries_and_keeps_fresh_ones(self, _get_setting):
        team = cast(Team, SimpleNamespace(uuid="team-uuid"))
        now = time.monotonic()
        _TEAM_FLAG_CACHE[("expired-team-uuid", "managed-viewsets")] = (now - 100, True)
        _TEAM_FLAG_CACHE[("fresh-team-uuid", "managed-viewsets")] = (now, True)

        with patch("posthog.hogql.database.database._TEAM_FLAG_CACHE_MAX_ENTRIES", 2):
            _cached_team_flag("managed-viewsets", team, Mock(return_value=True))

        assert ("expired-team-uuid", "managed-viewsets") not in _TEAM_FLAG_CACHE
        assert ("fresh-team-uuid", "managed-viewsets") in _TEAM_FLAG_CACHE
        assert (str(team.uuid), "managed-viewsets") in _TEAM_FLAG_CACHE

    @patch("posthog.models.instance_setting.get_instance_setting", return_value=30)
    def test_lowering_the_ttl_applies_to_existing_entries(self, _get_setting):
        team = cast(Team, SimpleNamespace(uuid="team-uuid"))
        # Evaluated 61s ago: fresh under the mocked 30s TTL? No - so it must re-evaluate, even
        # though a 3600s TTL was in force when the entry was written.
        _TEAM_FLAG_CACHE[(str(team.uuid), "managed-viewsets")] = (time.monotonic() - 61, True)
        evaluate = Mock(return_value=False)

        assert _cached_team_flag("managed-viewsets", team, evaluate) is False
        assert evaluate.call_count == 1

    @patch("posthog.models.instance_setting.get_instance_setting", return_value=30)
    def test_concurrent_inserts_during_cap_sweep_do_not_raise(self, _get_setting):
        now = time.monotonic()
        for index in range(64):
            _TEAM_FLAG_CACHE[(f"expired-{index}", "managed-viewsets")] = (now - 100, True)

        barrier = threading.Barrier(4)
        errors: list[Exception] = []

        def hammer(worker: int) -> None:
            try:
                barrier.wait()
                for iteration in range(200):
                    team = cast(Team, SimpleNamespace(uuid=f"team-{worker}-{iteration}"))
                    assert _cached_team_flag("managed-viewsets", team, Mock(return_value=True)) is True
            except Exception as e:
                errors.append(e)

        with patch("posthog.hogql.database.database._TEAM_FLAG_CACHE_MAX_ENTRIES", 32):
            threads = [threading.Thread(target=hammer, args=(worker,)) for worker in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert errors == []


def _warehouse_rows_cache_events(mode: str, result: str) -> float:
    return (
        REGISTRY.get_sample_value("hogql_database_warehouse_rows_cache_total", {"mode": mode, "result": result}) or 0.0
    )


def _rename_view_with_queryset_update(test: "TestWarehouseRowsCache") -> None:
    DataWarehouseSavedQuery.objects.filter(team_id=test.team.pk, name="cached_view").update(name="renamed_view")


def _set_team_modifiers_with_raw_sql(test: "TestWarehouseRowsCache") -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            f"UPDATE {Team._meta.db_table} SET modifiers = %s WHERE id = %s",
            [json.dumps({"sessionTableVersion": "v3"}), test.team.pk],
        )


def _rename_table_with_bulk_update(test: "TestWarehouseRowsCache") -> None:
    table = DataWarehouseTable.raw_objects.get(team_id=test.team.pk, name="cached_table")
    table.name = "bulk_renamed_table"
    DataWarehouseTable.raw_objects.bulk_update([table], ["name"])


def _hard_delete_join(test: "TestWarehouseRowsCache") -> None:
    DataWarehouseJoin.objects.filter(team_id=test.team.pk, field_name="cached_join").delete()


def _soft_delete_table(test: "TestWarehouseRowsCache") -> None:
    DataWarehouseTable.raw_objects.filter(team_id=test.team.pk, name="cached_table").update(deleted=True)


def _undelete_table(test: "TestWarehouseRowsCache") -> None:
    DataWarehouseTable.raw_objects.filter(team_id=test.team.pk, name="cached_table").update(deleted=False)


def _insert_expression(test: "TestWarehouseRowsCache") -> None:
    with team_scope(test.team.pk, canonical=True):
        DataWarehouseExpression.objects.create(
            team=test.team, table_name="events", field_name="doubled_event", expression="concat(event, event)"
        )


def _add_stripe_revenue_source(test: "TestWarehouseRowsCache") -> None:
    source = ExternalDataSource.objects.create(
        team=test.team,
        source_id="acme",
        connection_id="acme",
        status=ExternalDataSource.Status.COMPLETED,
        source_type=ExternalDataSourceType.STRIPE,
        prefix="acme",
    )
    charges = DataWarehouseTable.objects.create(
        name="acme_stripe_charge",
        team=test.team,
        columns={"id": "String"},
        url_pattern="",
        external_data_source=source,
    )
    ExternalDataSchema.objects.create(team=test.team, name="Charge", source=source, table=charges)


def _turn_off_stripe_revenue(test: "TestWarehouseRowsCache") -> None:
    revenue_config = ExternalDataSource._meta.get_field("revenue_analytics_config").related_model
    assert isinstance(revenue_config, type)
    source = ExternalDataSource.objects.get(team_id=test.team.pk, prefix="acme")
    revenue_config._default_manager.update_or_create(external_data_source=source, defaults={"enabled": False})


def _has_revenue_view(database: Database) -> bool:
    return any("revenue" in name for name in database.get_view_names())


def _warehouse_rows(**collections: Any) -> WarehouseRows:
    empty = WarehouseRows(
        saved_queries=(),
        endpoint_saved_queries=(),
        joins=(),
        expressions=(),
        tables=(),
        backing_table_ids=frozenset(),
    )
    return dataclasses.replace(empty, **collections)


def _table_with_schemas(table: DataWarehouseTable, schemas: list[ExternalDataSchema]) -> DataWarehouseTable:
    table = copy.copy(table)
    table.__dict__["_active_external_data_schemas"] = schemas
    return table


class TestWarehouseRowsComparison(TestCase):
    @parameterized.expand(
        [("joins", DataWarehouseJoin), ("expressions", DataWarehouseExpression), ("tables", DataWarehouseTable)]
    )
    def test_rows_fetched_in_another_order_compare_equal(self, collection: str, model: type[Any]) -> None:
        first, second = model(), model()

        cached = _warehouse_rows(**{collection: (first, second)})
        fresh = _warehouse_rows(**{collection: (second, first)})

        assert first_difference(cached, fresh) is None

    def test_rows_that_skipped_revenue_sources_compare_equal_to_rows_that_read_them(self) -> None:
        source = RevenueSource(
            id=uuid.UUID(int=1),
            source_type="Stripe",
            prefix="acme",
            enabled=True,
            include_invoiceless_charges=True,
            schemas=(),
        )

        assert first_difference(_warehouse_rows(), _warehouse_rows(revenue_sources=(source,))) is None
        assert (
            first_difference(_warehouse_rows(revenue_sources=()), _warehouse_rows(revenue_sources=(source,)))
            == "RevenueSource"
        )

    def test_schemas_attached_in_another_order_compare_equal(self) -> None:
        table = DataWarehouseTable(name="contacts")
        schemas = [ExternalDataSchema(name="a"), ExternalDataSchema(name="b")]

        cached = _warehouse_rows(tables=(_table_with_schemas(table, schemas),))
        fresh = _warehouse_rows(tables=(_table_with_schemas(table, schemas[::-1]),))

        assert first_difference(cached, fresh) is None


class TestWarehouseRowsCache(NonAtomicBaseTest):
    # Not TestCase: its per-test transaction would make every build bypass the cache.
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self):
        super().setUp()
        # In setUp, not on the class: NonAtomicBaseTest.setUpClass never enables class-level overrides.
        cache_on = override_settings(HOGQL_WAREHOUSE_ROWS_CACHE_MODE="on")
        cache_on.enable()
        self.addCleanup(cache_on.disable)
        self.addCleanup(clear_warehouse_rows_cache)

    def build(self, team_id: int | None = None) -> Database:
        # By id, so each build reads the team row as it is now.
        return Database.create_for(team_id=team_id or self.team.pk, user=self.user)

    def _create_catalog(self) -> None:
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        DataWarehouseTable.objects.create(
            name="cached_table", team=self.team, columns={"id": "String"}, credential=credential, url_pattern=""
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="cached_view",
            query={"query": "SELECT id FROM cached_table"},
            columns={"id": "String"},
            status=DataWarehouseSavedQuery.Status.COMPLETED,
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="event",
            joining_table_name="cached_table",
            joining_table_key="id",
            field_name="cached_join",
            configuration={"experiments_optimized": False},
        )

    @parameterized.expand(
        [
            param(
                "queryset_update_of_saved_query",
                write=_rename_view_with_queryset_update,
                shows_write=lambda db: db.has_table("renamed_view"),
            ),
            param(
                "raw_sql_update_of_team_modifiers",
                write=_set_team_modifiers_with_raw_sql,
                shows_write=lambda db: isinstance(db.get_table("sessions"), SessionsTableV3),
            ),
            param(
                "bulk_update_of_table",
                write=_rename_table_with_bulk_update,
                shows_write=lambda db: db.has_table("bulk_renamed_table"),
            ),
            param(
                "hard_delete_of_join",
                write=_hard_delete_join,
                shows_write=lambda db: "cached_join" not in db.get_table("events").fields,
            ),
            param(
                "soft_delete_of_table",
                write=_soft_delete_table,
                shows_write=lambda db: not db.has_table("cached_table"),
            ),
            param(
                "undelete_of_table",
                prepare=_soft_delete_table,
                write=_undelete_table,
                shows_write=lambda db: db.has_table("cached_table"),
            ),
            param(
                "insert_of_expression",
                write=_insert_expression,
                shows_write=lambda db: "doubled_event" in db.get_table("events").fields,
            ),
            param(
                "revenue_turned_off_for_a_source",
                prepare=_add_stripe_revenue_source,
                write=_turn_off_stripe_revenue,
                shows_write=lambda db: not _has_revenue_view(db),
            ),
        ]
    )
    def test_build_sees_a_write_made_after_the_rows_were_cached(
        self,
        _name: str,
        write: Callable[["TestWarehouseRowsCache"], None],
        shows_write: Callable[[Database], bool],
        prepare: Callable[["TestWarehouseRowsCache"], None] | None = None,
    ) -> None:
        self._create_catalog()
        if prepare is not None:
            prepare(self)
        before = self.build()
        hits = _warehouse_rows_cache_events("on", "hit")
        assert not shows_write(self.build())
        assert _warehouse_rows_cache_events("on", "hit") == hits + 1

        write(self)

        assert not shows_write(before)
        assert shows_write(self.build())

    def test_expression_written_under_the_parent_team_reaches_a_child_environment(self) -> None:
        child = Team.objects.create(organization=self.organization, project=self.team.project, parent_team=self.team)
        assert "doubled_event" not in self.build(child.pk).get_table("events").fields

        _insert_expression(self)

        assert "doubled_event" in self.build(child.pk).get_table("events").fields

    def test_managed_viewsets_flag_decides_which_cached_saved_queries_the_build_exposes(self) -> None:
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="managed_view",
            managed_viewset=DataWarehouseManagedViewSet.objects.create(
                team=self.team, kind=DataWarehouseManagedViewSetKind.REVENUE_ANALYTICS
            ),
            query={"query": "SELECT 1 AS id"},
            columns={"id": "String"},
        )

        with patch("posthog.hogql.database.database._is_managed_viewset_enabled", return_value=False):
            flag_off = self.build()
        hits = _warehouse_rows_cache_events("on", "hit")
        with patch("posthog.hogql.database.database._is_managed_viewset_enabled", return_value=True):
            flag_on = self.build()

        assert _warehouse_rows_cache_events("on", "hit") == hits + 1
        assert not flag_off.has_table("managed_view")
        assert flag_on.has_table("managed_view")

    def test_fetch_reads_the_snapshot_its_fingerprint_was_taken_in(self) -> None:
        fetch = Database._fetch_warehouse_rows

        def commit_a_table_elsewhere() -> None:
            DataWarehouseTable.objects.create(
                name="late_table", team=self.team, columns={"id": "String"}, url_pattern=""
            )
            connections.close_all()

        def write_then_fetch(team: Team, **kwargs: Any) -> Any:
            # A thread gets its own connection, so this write commits outside the build's transaction,
            # after the fingerprint and before the fetch.
            writer = threading.Thread(target=commit_a_table_elsewhere)
            writer.start()
            writer.join()
            return fetch(team, **kwargs)

        with patch.object(Database, "_fetch_warehouse_rows", side_effect=write_then_fetch):
            during_write = self.build()

        assert not during_write.has_table("late_table")
        assert self.build().has_table("late_table")

    def test_build_inside_an_open_transaction_bypasses_the_cache(self) -> None:
        self._create_catalog()
        bypasses = _warehouse_rows_cache_events("on", "bypass")

        with transaction.atomic():
            database = self.build()

        assert _warehouse_rows_cache_events("on", "bypass") == bypasses + 1
        assert database.has_table("cached_view")

    def _create_synced_table(self) -> DataWarehouseTable:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="acme",
            connection_id="acme",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.HUBSPOT,
            prefix="acme",
        )
        synced_table = DataWarehouseTable.objects.create(
            name="acme_hubspot_contacts",
            team=self.team,
            columns={"id": "String", "company_id": "String"},
            credential=DataWarehouseCredential.objects.get(team=self.team),
            url_pattern="",
            external_data_source=source,
        )
        ExternalDataSchema.objects.create(team=self.team, name="contacts", source=source, table=synced_table)
        return synced_table

    def test_cache_hit_runs_no_warehouse_queries(self) -> None:
        self._create_catalog()
        self._create_synced_table()
        Database._fetch_sources(team=self.team, user=self.user)

        with self.assertNumQueries(4):  # BEGIN, the isolation level, the fingerprint, COMMIT
            rows = get_warehouse_rows(
                self.team,
                partial(Database._fetch_warehouse_rows, self.team, timings=HogQLTimings()),
                mode=WarehouseRowsCacheMode.ON,
            )
        sources = Database._fetch_sources(team=self.team, user=self.user)

        with self.assertNumQueries(0):
            database = Database._build_from_sources(sources)
            for name in database.get_warehouse_table_names() + database.get_view_names():
                database.get_table(name)

        assert any(query.name == "cached_view" for query in rows.saved_queries)
        assert database.has_table("cached_view")

    def test_builds_from_one_cached_entry_do_not_share_state(self) -> None:
        self._create_catalog()
        first = self.build()
        second = self.build()

        first.get_table("cached_table").fields["injected"] = StringDatabaseField(name="injected")
        first_join = cast(LazyJoin, first.get_table("events").fields["cached_join"])
        first_join.resolver_params["configuration"]["experiments_optimized"] = True

        second_join = cast(LazyJoin, second.get_table("events").fields["cached_join"])
        assert "injected" not in second.get_table("cached_table").fields
        assert second_join.resolver_params["configuration"] == {"experiments_optimized": False}
        assert "injected" not in self.build().get_table("cached_table").fields

    def test_serialization_keeps_build_metadata_and_reads_the_current_job_timestamp(self) -> None:
        self._create_catalog()
        table = self._create_synced_table()
        name = "hubspot.acme.contacts"
        first = self.build()
        second = self.build()
        first_table = cast(
            DatabaseSchemaDataWarehouseTable,
            first.serialize(HogQLContext(team_id=self.team.pk, database=first), {name})[name],
        )
        assert first_table.source is not None
        assert first_table.source.last_synced_at is None

        DataWarehouseTable.raw_objects.filter(pk=table.pk).update(name="renamed_table")
        pipeline_id = table.external_data_source_id
        assert pipeline_id is not None
        job = ExternalDataJob.objects.create(
            team=self.team, pipeline_id=pipeline_id, status=ExternalDataJob.Status.COMPLETED
        )
        second_table = cast(
            DatabaseSchemaDataWarehouseTable,
            second.serialize(HogQLContext(team_id=self.team.pk, database=second), {name})[name],
        )

        assert second_table.id == str(table.pk)
        assert second_table.source is not None
        assert second_table.source.last_synced_at == str(job.created_at)

    @parameterized.expand([("unchanged_team", False, "hit_match"), ("corrupted_revenue_config", True, "hit_mismatch")])
    @override_settings(HOGQL_WAREHOUSE_ROWS_CACHE_MODE="shadow")
    def test_shadow_mode_compares_the_cache_with_a_fresh_fetch(
        self, _name: str, corrupt_revenue_config: bool, expected_result: str
    ) -> None:
        self._create_catalog()
        synced_table = self._create_synced_table()
        self.build()
        if corrupt_revenue_config:
            (entry,) = warehouse_rows_cache._cache.values()
            cached_table = next(table for table in entry.rows.tables if table.pk == synced_table.pk)
            cached_source = cached_table.external_data_source
            assert cached_source is not None
            cached_config = cached_source.revenue_analytics_config
            cached_config.include_invoiceless_charges = not cached_config.include_invoiceless_charges
        expected = _warehouse_rows_cache_events("shadow", expected_result)
        compare = warehouse_rows_cache.first_difference

        def compare_without_queries(cached: WarehouseRows, fresh: WarehouseRows) -> str | None:
            with self.assertNumQueries(0):
                return compare(cached, fresh)

        with patch.object(warehouse_rows_cache, "first_difference", side_effect=compare_without_queries):
            database = self.build()

        assert _warehouse_rows_cache_events("shadow", expected_result) == expected + 1
        assert database.has_table("cached_table")

    @parameterized.expand([("on", "hit"), ("shadow", "hit_match")])
    def test_attached_schemas_count_towards_admission_and_eviction(self, mode: str, hit: str) -> None:
        def create_table(team: Team) -> DataWarehouseTable:
            source = ExternalDataSource.objects.create(
                team=team, source_id="example", source_type=ExternalDataSourceType.HUBSPOT
            )
            table = DataWarehouseTable.objects.create(
                name="contacts", team=team, external_data_source=source, columns={"id": "String"}, url_pattern=""
            )
            ExternalDataSchema.objects.create(team=team, name="active_contacts", source=source, table=table)
            return table

        def read_catalog(team: Team) -> WarehouseRows:
            return get_warehouse_rows(
                team,
                partial(Database._fetch_warehouse_rows, team, timings=HogQLTimings()),
                mode=WarehouseRowsCacheMode(mode),
            )

        table = create_table(self.team)
        other_team = Team.objects.create(
            organization=self.organization, project=self.team.project, parent_team=self.team
        )
        create_table(other_team)
        with (
            patch.object(warehouse_rows_cache, "WAREHOUSE_ROWS_CACHE_MAX_ENTRY_WEIGHT", 5),
            patch.object(
                warehouse_rows_cache,
                "_cache",
                TTLCache(
                    maxsize=9,
                    ttl=warehouse_rows_cache.WAREHOUSE_ROWS_CACHE_TTL_SECONDS,
                    getsizeof=warehouse_rows_cache._cache.getsizeof,
                ),
            ),
        ):
            read_catalog(self.team)
            hits = _warehouse_rows_cache_events(mode, hit)
            read_catalog(self.team)
            assert _warehouse_rows_cache_events(mode, hit) == hits + 1

            read_catalog(other_team)
            read_catalog(self.team)
            assert _warehouse_rows_cache_events(mode, hit) == hits + 1

            source_id = table.external_data_source_id
            assert source_id is not None
            ExternalDataSchema.objects.create(
                team=self.team, name="additional_contacts", source_id=source_id, table=table
            )
            for _ in range(2):
                assert [row.pk for row in read_catalog(self.team).tables] == [table.pk]
            assert _warehouse_rows_cache_events(mode, hit) == hits + 1

    @parameterized.expand(["deleted_views", "schema_fanout"])
    def test_oversized_fingerprint_fetches_fresh_even_when_live_catalog_fits(self, input_kind: str) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team, source_id="example", source_type=ExternalDataSourceType.HUBSPOT
        )
        table = DataWarehouseTable.objects.create(
            name="hubspot_contacts",
            team=self.team,
            external_data_source=source,
            columns={"id": "String"},
            url_pattern="",
        )

        def add_fingerprint_input(index: int) -> None:
            if input_kind == "deleted_views":
                DataWarehouseSavedQuery.objects.create(
                    team=self.team, name=f"retired_view_{index}", query={"query": "SELECT 1"}, deleted=True
                )
            else:
                ExternalDataSchema.objects.create(
                    team=self.team, name=f"contacts_{index}", source=source, table=table, deleted=True
                )

        fetch = Mock(wraps=partial(Database._fetch_warehouse_rows, self.team, timings=HogQLTimings()))
        bypasses = _warehouse_rows_cache_events("on", "bypass_oversized")
        with patch.object(warehouse_rows_cache, "WAREHOUSE_ROWS_CACHE_MAX_ENTRY_WEIGHT", 4):
            for index in range(4):
                add_fingerprint_input(index)
            get_warehouse_rows(self.team, fetch, mode=WarehouseRowsCacheMode.ON)
            get_warehouse_rows(self.team, fetch, mode=WarehouseRowsCacheMode.ON)
            fetch.assert_called_once()

            add_fingerprint_input(4)
            for _ in range(2):
                rows = get_warehouse_rows(self.team, fetch, mode=WarehouseRowsCacheMode.ON)
                assert [row.pk for row in rows.tables] == [table.pk]
                assert not rows.saved_queries

        assert fetch.call_count == 3
        assert _warehouse_rows_cache_events("on", "bypass_oversized") == bypasses + 2

    @parameterized.expand(["on", "shadow"])
    def test_fingerprint_error_rolls_back_before_fetching(self, mode: str) -> None:
        self._create_catalog()
        fetch = Database._fetch_warehouse_rows

        def fail_fingerprint(_team: Team, *, alias: str) -> None:
            with connections[alias].cursor() as cursor:
                cursor.execute("SELECT 1 / 0")

        def fetch_outside_snapshot() -> WarehouseRows:
            assert not connection.in_atomic_block
            return fetch(self.team, timings=HogQLTimings())

        errors = _warehouse_rows_cache_events(mode, "error")
        with patch.object(warehouse_rows_cache, "fingerprint", side_effect=fail_fingerprint):
            rows = get_warehouse_rows(self.team, fetch_outside_snapshot, mode=WarehouseRowsCacheMode(mode))

        assert [table.name for table in rows.tables] == ["cached_table"]
        assert _warehouse_rows_cache_events(mode, "error") == errors + 1

    @parameterized.expand([("on", "fetch"), ("shadow", "fetch"), ("on", "commit"), ("shadow", "commit")])
    def test_fetch_or_commit_errors_propagate_without_retry(self, mode: str, stage: str) -> None:
        failing = Mock(side_effect=DatabaseError("catalog read failed"))
        fetch = Mock(wraps=partial(Database._fetch_warehouse_rows, self.team, timings=HogQLTimings()))
        if stage == "fetch":
            fetch.side_effect = failing
        commit = failing if stage == "commit" else connection.commit

        with patch.object(connection, "commit", commit), self.assertRaisesRegex(DatabaseError, "catalog read failed"):
            get_warehouse_rows(self.team, fetch, mode=WarehouseRowsCacheMode(mode))

        fetch.assert_called_once()
        assert not warehouse_rows_cache._cache
        assert not warehouse_rows_cache._inflight_fetches

    @parameterized.expand(["success", "failure", "timeout"])
    def test_follower_waits_outside_its_snapshot(self, owner_outcome: str) -> None:
        owner_fetching, follower_waiting, release_owner, resume_follower = (threading.Event() for _ in range(4))
        fetch = partial(Database._fetch_warehouse_rows, self.team, timings=HogQLTimings())

        def fetch_as_owner() -> WarehouseRows:
            owner_fetching.set()
            assert release_owner.wait(timeout=10)
            if owner_outcome == "failure":
                raise RuntimeError("owner failed")
            return fetch()

        def read_rows(loader: Callable[[], WarehouseRows]) -> WarehouseRows:
            try:
                return get_warehouse_rows(self.team, loader, mode=WarehouseRowsCacheMode.ON)
            finally:
                connections.close_all()

        with (
            patch.object(warehouse_rows_cache, "WAREHOUSE_ROWS_CACHE_WAIT_SECONDS", 10),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            owner = workers.submit(read_rows, fetch_as_owner)
            try:
                assert owner_fetching.wait(timeout=10)
                (flight,) = warehouse_rows_cache._inflight_fetches.values()
                wait = flight.done.wait

                def observe_wait(timeout: float) -> bool:
                    assert not connection.in_atomic_block
                    assert 0 < timeout <= 10
                    follower_waiting.set()
                    assert resume_follower.wait(timeout=10)
                    return False if owner_outcome == "timeout" else wait(timeout=timeout)

                with patch.object(flight.done, "wait", side_effect=observe_wait):
                    follower = workers.submit(read_rows, fetch)
                    assert follower_waiting.wait(timeout=10)
                    DataWarehouseTable.objects.create(
                        name="new_table", team=self.team, columns={"id": "String"}, url_pattern=""
                    )
                    if owner_outcome != "timeout":
                        release_owner.set()
                    resume_follower.set()

                    rows = follower.result(timeout=10)
                    assert [table.name for table in rows.tables] == (
                        [] if owner_outcome == "success" else ["new_table"]
                    )
                    if owner_outcome == "timeout":
                        assert not warehouse_rows_cache._cache
            finally:
                release_owner.set()
                resume_follower.set()

            if owner_outcome == "failure":
                with self.assertRaisesRegex(RuntimeError, "owner failed"):
                    owner.result(timeout=10)
            else:
                assert not owner.result(timeout=10).tables

        assert not warehouse_rows_cache._inflight_fetches


class TestSourcesCacheConcurrency(TestCase):
    def setUp(self):
        clear_sources_cache()

    def tearDown(self):
        clear_sources_cache()

    @staticmethod
    def _stub_sources(row_count: int = 0) -> Any:
        return SimpleNamespace(
            group_types=[],
            saved_queries=[],
            endpoint_saved_queries=[],
            revenue_views=[],
            revenue_source_handles=[],
            warehouse_tables=[object()] * row_count,
            data_warehouse_joins=[],
            data_warehouse_expressions=[],
            event_modifier_saved_queries={},
            virtual_schemas=[],
        )

    def test_concurrent_misses_for_one_key_fetch_once(self):
        key = SourcesCacheKey(
            team_id=1, connection_id=None, modifiers_fingerprint="fp", bypass_warehouse_access_control=False
        )
        stub = self._stub_sources()
        fetch_count = 0
        fetch_entered = threading.Event()
        fetch_release = threading.Event()

        def fetch() -> Any:
            nonlocal fetch_count
            fetch_count += 1
            fetch_entered.set()
            assert fetch_release.wait(timeout=5)
            return stub

        results: list[Any] = []
        threads = [threading.Thread(target=lambda: results.append(get_or_fetch_sources(key, fetch))) for _ in range(2)]
        for thread in threads:
            thread.start()
        assert fetch_entered.wait(timeout=5)
        fetch_release.set()
        for thread in threads:
            thread.join(timeout=5)

        assert fetch_count == 1
        assert results == [stub, stub]

    def test_waiters_wake_and_retry_when_the_owner_fetch_raises(self):
        key = SourcesCacheKey(
            team_id=1, connection_id=None, modifiers_fingerprint="fp", bypass_warehouse_access_control=False
        )
        stub = self._stub_sources()
        owner_entered = threading.Event()
        owner_release = threading.Event()

        def failing_fetch() -> Any:
            owner_entered.set()
            assert owner_release.wait(timeout=5)
            raise RuntimeError("fetch failed")

        def owner() -> None:
            with suppress(RuntimeError):
                get_or_fetch_sources(key, failing_fetch)

        results: list[Any] = []
        owner_thread = threading.Thread(target=owner)
        waiter_thread = threading.Thread(target=lambda: results.append(get_or_fetch_sources(key, lambda: stub)))
        owner_thread.start()
        assert owner_entered.wait(timeout=5)
        waiter_thread.start()
        owner_release.set()
        owner_thread.join(timeout=5)
        waiter_thread.join(timeout=5)

        assert not waiter_thread.is_alive()
        assert results == [stub]

    def test_oversized_sources_are_returned_but_not_cached(self):
        key = SourcesCacheKey(
            team_id=1, connection_id=None, modifiers_fingerprint="fp", bypass_warehouse_access_control=False
        )
        fetch_count = 0

        def fetch() -> Any:
            nonlocal fetch_count
            fetch_count += 1
            return self._stub_sources(row_count=SOURCES_CACHE_MAX_ENTRY_WEIGHT + 1)

        first = get_or_fetch_sources(key, fetch)
        second = get_or_fetch_sources(key, fetch)

        assert fetch_count == 2
        assert first is not None and second is not None


class TestCreateForPosthogTables(BaseTest):
    def test_builds_without_the_full_fetch_and_applies_modifiers(self):
        modifiers = HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V2)
        with (
            self.is_cloud(True),
            patch.object(Database, "_fetch_sources", side_effect=AssertionError("full database build")),
            CaptureQueriesContext(connection) as queries,
        ):
            database = Database.create_for_posthog_tables(self.team, modifiers=modifiers)

        # The query count varies with the mode and the settings cache, so the test checks which tables the build reads.
        tables_read = {
            table
            for query in queries.captured_queries
            for table in re.findall(r'(?:FROM|JOIN|INTO|UPDATE) "(\w+)"', query["sql"])
        }
        assert "feature_flags_organizationfeatureflagsconfig" in tables_read
        assert tables_read <= {"feature_flags_organizationfeatureflagsconfig", "posthog_instancesetting"}

        assert isinstance(database.get_table("raw_sessions"), RawSessionsTableV2)
        assert "events" in database.get_posthog_table_names()
        assert database.get_warehouse_table_names() == []

    def test_removes_gated_system_tables(self):
        database = Database.create_for_posthog_tables(self.team)

        system_table_names = database.get_system_table_names()
        assert "system.feature_flags" not in system_table_names
        assert "system.activity_logs" not in system_table_names
        assert "system.customer_tasks" not in system_table_names
        with pytest.raises(TableAccessDeniedError):
            database.get_table("system.activity_logs")
