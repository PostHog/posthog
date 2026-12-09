import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast

import time_machine
from posthog.test.base import APIBaseTest, BaseTest
from unittest import mock
from unittest.mock import AsyncMock, patch

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connection
from django.http import Http404
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from clickhouse_driver.errors import ServerException
from parameterized import parameterized
from prometheus_client import REGISTRY
from rest_framework import exceptions
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from posthog.schema import (
    DatabaseSchemaQuery,
    DatabaseSchemaQueryResponse,
    HogLanguage,
    HogQLAutocomplete,
    HogQLAutocompleteResponse,
)

from posthog.hogql.database.database import Database
from posthog.hogql.database.models import SavedQuery as HogQLSavedQuery
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.query import HogQLQueryExecutor

from posthog.api.services.query import process_query_model
from posthog.constants import AvailableFeature
from posthog.errors import CHQueryErrorS3Error, wrap_clickhouse_query_error
from posthog.models import ActivityLog
from posthog.models.organization import OrganizationMembership
from posthog.models.scoping import team_scope
from posthog.rate_limit import ModelRenameBurstRateThrottle

from products.access_control.backend.models.access_control import AccessControl
from products.data_catalog.backend.facade import api as data_catalog_api
from products.data_modeling.backend.facade.api import (
    TRINO_INCREMENTAL_SCOPE,
    ModelRenameBlocked,
    ModelRenameBlockedError,
    ModelRenamePlan,
    ModelRenamePlanStaleError,
    ModelRenameRefusedError,
    ModelRenameTooLargeError,
    UnsatisfiableFrequencyError,
    definition_fingerprint,
    get_incremental_config,
    mark_node_suspended,
    resolve_write_plan,
    suspension_state,
)
from products.data_modeling.backend.facade.flags import CONNECTION_MODELS_FEATURE_FLAG
from products.data_modeling.backend.facade.models import (
    CONNECTION_SAVE_REASON,
    DAG,
    DataModelingJob,
    DataModelingJobEngine,
    DataWarehouseManagedViewSet,
    DataWarehouseSavedQuery,
    DataWarehouseSavedQueryColumnAnnotation,
    Edge,
    Node,
    NodeType,
    ViewColumnSource,
    ViewEngine,
    ViewEngineDialect,
    ViewEngineTarget,
)
from products.data_modeling.backend.facade.tasks import refresh_downstream_view_columns
from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin
from products.data_tools.backend.models.datawarehouse_saved_query_folder import DataWarehouseSavedQueryFolder
from products.data_warehouse.backend.presentation.views.saved_query.editing import (
    BREAKING_COLUMN_CHANGE_CODE,
    INCREMENTAL_CONFIG_CHANGED_REFUSAL,
    MAX_CLIENT_TYPE_COLUMNS,
    DataWarehouseSavedQuerySerializer,
    _capture_unless_user_error,
)
from products.data_warehouse.backend.presentation.views.saved_query.rename_reporting import RenameReport, rename_outcome
from products.data_warehouse.backend.presentation.views.saved_query.viewset import (
    DataWarehouseSavedQueryViewSet,
    SavedQueryMaterializeSerializer,
    SavedQueryResumeSchedulesRequestSerializer,
    SavedQueryRunSerializer,
)
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.types import DataWarehouseManagedViewSetKind


def _hogql_database_builds(trigger: str) -> float:
    return REGISTRY.get_sample_value("hogql_database_build_total", {"trigger": trigger}) or 0.0


def log_in_with_access_to_source(test: APIBaseTest, source: ExternalDataSource, access_level: str) -> None:
    test.organization.available_product_features = [
        {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
    ]
    test.organization.save()
    member = test._create_user("member@example.com")
    AccessControl.objects.create(
        team=test.team,
        resource="external_data_source",
        resource_id=str(source.pk),
        organization_member=OrganizationMembership.objects.get(user=member, organization=test.organization),
        access_level=access_level,
    )
    test.client.force_login(member)


class TestSavedQuery(APIBaseTest):
    def test_query_rejects_excessive_view_expansion_before_execution(self) -> None:
        previous = ""
        for name in ("leaf", "middle", "top"):
            query = f"select a.x from {previous} a join {previous} b on a.x = b.x" if previous else "select 1 as x"
            view = DataWarehouseSavedQuery(team=self.team, name=name, query={"kind": "HogQLQuery", "query": query})
            view.set_columns({"x": {"hogql": "integer", "clickhouse": "Int64", "valid": True}})
            view.save()
            previous = name

        with (
            patch("posthog.hogql.compilation.MAX_VIEW_EXPANSIONS", 6),
            patch("posthog.hogql.query.sync_execute") as execute,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/query/",
                {"query": {"kind": "HogQLQuery", "query": "select * from top"}, "refresh": "force_blocking"},
            )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("saved view expansions", response.json()["detail"])
        execute.assert_not_called()

    def test_soft_create_still_skips_column_inference(self) -> None:
        with patch.object(DataWarehouseSavedQuery, "get_columns", side_effect=AssertionError("inference ran")):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/",
                {"name": "constant_view", "query": {"kind": "HogQLQuery", "query": "select 1"}, "soft_update": True},
            )
        self.assertEqual(response.status_code, 201, response.content)

    def test_create_with_folder(self):
        folder = DataWarehouseSavedQueryFolder.objects.create(team=self.team, name="Marketing", created_by=self.user)

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
                "folder_id": str(folder.id),
            },
        )

        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()
        self.assertEqual(saved_query["folder_id"], str(folder.id))
        self.assertEqual(saved_query["folder_name"], "Marketing")

    def test_create_with_other_team_folder_id_matches_nonexistent_folder_error(self):
        other_team = self.create_team_with_organization(organization=self.organization)
        other_team_folder = DataWarehouseSavedQueryFolder.objects.create(
            team=other_team, name="Other team folder", created_by=self.user
        )
        missing_folder_id = uuid.uuid4()

        other_team_response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
                "folder_id": str(other_team_folder.id),
            },
        )
        missing_folder_response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
                "folder_id": str(missing_folder_id),
            },
        )

        self.assertEqual(other_team_response.status_code, 400, other_team_response.content)
        self.assertEqual(missing_folder_response.status_code, 400, missing_folder_response.content)
        self.assertEqual(other_team_response.json()["attr"], "folder_id")
        self.assertEqual(missing_folder_response.json()["attr"], "folder_id")
        self.assertEqual(other_team_response.json()["code"], "does_not_exist")
        self.assertEqual(missing_folder_response.json()["code"], "does_not_exist")
        self.assertTrue(other_team_response.json()["detail"].endswith("- object does not exist."))
        self.assertTrue(missing_folder_response.json()["detail"].endswith("- object does not exist."))

    @parameterized.expand([("bare", "event_view"), ("namespaced", "models.event_view")])
    def test_create(self, _case: str, name: str):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": name,
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()
        self.assertEqual(saved_query["name"], name)
        self.assertEqual(
            saved_query["columns"],
            [
                {
                    "key": "event",
                    "name": "event",
                    "type": "string",
                    "schema_valid": True,
                    "fields": None,
                    "table": None,
                    "chain": None,
                    "description": None,
                }
            ],
        )
        self.assertIsNotNone(saved_query["latest_history_id"])

    def test_create_raw_managed_trino_view(self) -> None:
        trino_sql = 'SELECT * FROM "warehouse_catalog".production.hub_occupancy'
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/",
                {
                    "name": "hub_occupancy",
                    "query": {
                        "kind": "HogQLQuery",
                        "query": trino_sql,
                        "executionTarget": "managed_trino",
                        "sendRawQuery": True,
                    },
                    "types": [["hub_id", "Int64"], ["occupied_at", "DateTime64(6)"]],
                },
                format="json",
            )
        self.assertEqual(response.status_code, 201, response.content)
        # The sidebar adds the created view from this response, before any list reload.
        self.assertEqual(
            {key: response.json()["engine"][key] for key in ("target", "dialect")},
            {"target": "managed_trino", "dialect": "raw"},
        )
        view = DataWarehouseSavedQuery.objects.get(id=response.json()["id"])
        assert view.query is not None and view.columns is not None
        self.assertEqual(view.query["query"], trino_sql)
        self.assertEqual(view.query["executionTarget"], "managed_trino")
        self.assertEqual(set(view.columns), {"hub_id", "occupied_at"})
        self.assertFalse(Node.objects.filter(saved_query=view).exists())

        # The sidebar lists raw Trino views only under hosted Trino, so the list must mark them.
        for flag_enabled in (True, False):
            with patch("posthoganalytics.feature_enabled", return_value=flag_enabled):
                listed = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/").json()
            rows = {row["name"]: row for row in listed["results"]}
            self.assertEqual(
                {key: rows["hub_occupancy"]["engine"][key] for key in ("target", "dialect")},
                {"target": "managed_trino", "dialect": "raw"}
                if flag_enabled
                else {"target": "clickhouse", "dialect": "hogql"},
            )

        # HogQL on ClickHouse cannot expand Trino SQL, so the view stays out of the HogQL database.
        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {"query": {"kind": "HogQLQuery", "query": "select * from hub_occupancy"}},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        # Expanding the view would fail on its inner Trino table instead, so the view name pins the filter.
        self.assertIn("Unknown table `hub_occupancy`", response.json()["detail"])

    @parameterized.expand([("live_source", False), ("deleted_source", True)])
    def test_list_marks_a_connection_view_without_the_trino_flag(self, _name: str, source_deleted: bool) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            source_type="Postgres",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            deleted=source_deleted,
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="hub_occupancy",
            query={"kind": "HogQLQuery", "query": "SELECT * FROM hub_occupancy", "connectionId": str(source.pk)},
        )
        with patch("posthoganalytics.feature_enabled", return_value=False):
            listed = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/").json()
        engine = {row["name"]: row["engine"] for row in listed["results"]}["hub_occupancy"]
        self.assertEqual(engine["target"], "connection")
        self.assertFalse(engine["capabilities"]["materialize"]["available"])

    def _direct_postgres_source_with_orders(self, **overrides: Any) -> ExternalDataSource:
        source = ExternalDataSource.objects.create(
            **{
                "team": self.team,
                "source_id": str(uuid.uuid4()),
                "connection_id": str(uuid.uuid4()),
                "status": ExternalDataSource.Status.COMPLETED,
                "source_type": "Postgres",
                "access_method": ExternalDataSource.AccessMethod.DIRECT,
                "prefix": "shop",
                "job_inputs": {"host": "localhost", "port": 5432, "database": "shop", "user": "u", "schema": "shop"},
                **overrides,
            }
        )
        DataWarehouseTable.objects.create(
            name="orders",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            url_pattern="",
            columns={
                "id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True},
                "amount": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True},
            },
        )
        return source

    @parameterized.expand(
        [
            ("hogql", "SELECT id FROM orders WHERE id > 1", False),
            ("raw", "SELECT id FROM orders WHERE payload->>'kind' = 'paid'", True),
        ]
    )
    def test_saving_a_view_on_a_direct_connection_is_refused(self, _name: str, sql: str, send_raw: bool) -> None:
        source = self._direct_postgres_source_with_orders()
        query = {
            "kind": "HogQLQuery",
            "query": sql,
            "connectionId": str(source.pk),
            **({"sendRawQuery": True} if send_raw else {}),
        }
        existing = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="event_counts", query={"kind": "HogQLQuery", "query": "SELECT 1 AS x"}
        )

        create = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {"name": "paid_orders", "query": query, "types": [["id", "Int64"]]},
            format="json",
        )
        update = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{existing.id}",
            {"query": query, "types": [["id", "Int64"]]},
            format="json",
        )

        for response in (create, update):
            self.assertEqual(response.status_code, 400, response.content)
            self.assertEqual(response.json()["detail"], CONNECTION_SAVE_REASON)
        self.assertFalse(DataWarehouseSavedQuery.objects.filter(team=self.team, name="paid_orders").exists())
        existing.refresh_from_db()
        self.assertEqual(existing.query, {"kind": "HogQLQuery", "query": "SELECT 1 AS x"})
        self.assertFalse(Node.objects.filter(team=self.team).exists())

    def _save_view_on_connection(
        self,
        source: ExternalDataSource,
        sql: str,
        name: str = "paid_orders",
        columns: tuple[str, ...] = ("id",),
        connection_id: str | None = None,
        column_type: str = "Int64",
        query_fields: dict[str, Any] | None = None,
    ) -> Any:
        return self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": name,
                "query": {
                    "kind": "HogQLQuery",
                    "query": sql,
                    "connectionId": connection_id or str(source.pk),
                    **(query_fields or {}),
                },
                "types": [[column, column_type] for column in columns],
            },
            format="json",
        )

    def _update_view_on_connection(self, saved: Any, body: dict[str, Any]) -> Any:
        return self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved.json()['id']}",
            {"edited_history_id": saved.json()["latest_history_id"], **body},
            format="json",
        )

    @parameterized.expand(
        [
            ("allowed", True, None, 200, str),
            ("allowed_with_an_uppercase_connection_id", True, None, 200, lambda source_id: str(source_id).upper()),
            ("allowed_with_an_unhyphenated_connection_id", True, None, 200, lambda source_id: source_id.hex),
            ("allowed_with_the_raw_flag_sent_as_a_string", True, None, 200, str, {"sendRawQuery": "true"}),
            ("connection_does_not_allow_builds", False, None, 400, str),
            ("viewer_of_the_connection", True, "viewer", 403, str),
            (
                "api_key_with_source_write",
                True,
                None,
                200,
                str,
                None,
                ["warehouse_view:write", "external_data_source:write"],
            ),
            ("api_key_without_source_write", True, None, 403, str, None, ["warehouse_view:write"]),
        ]
    )
    def test_a_hogql_view_on_a_direct_connection_saves_and_materializes_with_the_connection_models_flag(
        self,
        _name: str,
        view_materialization_enabled: bool,
        source_access_level: str | None,
        expected_status: int,
        spell_connection_id: Callable[[uuid.UUID], str],
        query_fields: dict[str, Any] | None = None,
        api_key_scopes: list[str] | None = None,
    ) -> None:
        source = self._direct_postgres_source_with_orders(view_materialization_enabled=view_materialization_enabled)
        if source_access_level is not None:
            log_in_with_access_to_source(self, source, source_access_level)

        with (
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG,
            ),
            patch.object(DataWarehouseSavedQuery, "schedule_materialization") as schedule_materialization,
            patch("products.data_modeling.backend.logic.node_materialization.sync_connect") as sync_connect,
        ):
            sync_connect.return_value = AsyncMock()
            saved = self._save_view_on_connection(
                source,
                "SELECT id FROM orders WHERE id > 1",
                connection_id=spell_connection_id(source.pk),
                query_fields=query_fields,
            )
            if api_key_scopes is not None:
                api_key = self.create_personal_api_key_with_scopes(api_key_scopes)
                self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")
            materialized = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved.json()['id']}/materialize"
            )
            ran = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved.json()['id']}/run/"
            )

        self.assertEqual(saved.status_code, 201, saved.content)
        self.assertEqual(saved.json()["query"]["connectionId"], str(source.pk))
        self.assertIs(saved.json()["query"]["sendRawQuery"], False)
        self.assertTrue(saved.json()["engine"]["capabilities"]["materialize"]["available"])
        self.assertTrue(Node.objects.filter(team=self.team, saved_query__name="paid_orders").exists())
        self.assertEqual(materialized.status_code, expected_status, materialized.content)
        self.assertEqual(ran.status_code, expected_status, ran.content)
        self.assertEqual(schedule_materialization.called, expected_status == 200)
        self.assertEqual(sync_connect.return_value.start_workflow.called, expected_status == 200)

    def test_a_catalog_build_checks_the_connection_models_flag_at_most_once(self) -> None:
        source = self._direct_postgres_source_with_orders()
        for name in ("paid_orders", "big_orders", "small_orders"):
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=name,
                query={"kind": "HogQLQuery", "query": "SELECT id FROM orders", "connectionId": str(source.pk)},
            )
        flag_checks: list[str] = []

        def feature_enabled(key: str, *_: Any, **__: Any) -> bool:
            if key == CONNECTION_MODELS_FEATURE_FLAG:
                flag_checks.append(key)
            return key == CONNECTION_MODELS_FEATURE_FLAG

        with patch("posthoganalytics.feature_enabled", side_effect=feature_enabled):
            Database.create_for(team=self.team)
            clickhouse_catalog_checks = len(flag_checks)
            connection_catalog = Database.create_for(team=self.team, connection_id=str(source.pk))

        self.assertEqual((clickhouse_catalog_checks, len(flag_checks)), (0, 1))
        self.assertTrue(connection_catalog.has_table("small_orders"))

    @parameterized.expand(
        [
            ("sql_of_a_materialized_view_by_a_source_editor", "edited", "sql", "editor", 200),
            ("sql_of_a_materialized_view_by_a_source_viewer", "edited", "sql", "viewer", 403),
            ("incremental_settings_of_a_materialized_view_by_a_source_viewer", "edited", "incremental", "viewer", 403),
            ("sql_of_a_view_a_materialized_view_reads_by_a_source_viewer", "reader", "sql", "viewer", 403),
            ("sql_of_a_view_nothing_materializes_by_a_source_viewer", None, "sql", "viewer", 200),
        ]
    )
    def test_changing_what_a_connection_build_writes_needs_edit_access_on_its_source(
        self,
        _name: str,
        materialized_view: str | None,
        change: str,
        source_access_level: str,
        expected_status: int,
    ) -> None:
        source = self._direct_postgres_source_with_orders(view_materialization_enabled=True)
        changes: dict[str, dict[str, Any]] = {
            "sql": {
                "query": {
                    "kind": "HogQLQuery",
                    "query": "SELECT id FROM orders WHERE id > 2",
                    "connectionId": str(source.pk),
                },
                "types": [["id", "Int64"]],
            },
            "incremental": {"incremental": {"enabled": False, "incremental_key": "id", "unique_key": ["id"]}},
        }

        with (
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG,
            ),
            patch.object(DataWarehouseSavedQuery, "schedule_materialization"),
        ):
            edited = self._save_view_on_connection(source, "SELECT id FROM orders WHERE id > 1")
            reader = self._save_view_on_connection(source, "SELECT id FROM paid_orders", name="paid_order_ids")
            views = {"edited": edited, "reader": reader}
            if materialized_view is not None:
                DataWarehouseSavedQuery.objects.filter(id=views[materialized_view].json()["id"]).update(
                    is_materialized=True,
                    incremental_config={"enabled": True, "incremental_key": "id", "unique_key": ["id"]},
                )
            log_in_with_access_to_source(self, source, source_access_level)
            response = self._update_view_on_connection(edited, changes[change])

        self.assertEqual(response.status_code, expected_status, response.content)

    @parameterized.expand([("materializing_a_star_view", False), ("editing_a_materialized_view_to_a_star", True)])
    def test_an_editor_denied_a_saved_expression_cannot_build_it_through_a_star(
        self, _name: str, materialized: bool
    ) -> None:
        source = self._direct_postgres_source_with_orders(view_materialization_enabled=True)
        with team_scope(self.team.id):
            expression = DataWarehouseExpression.objects.create(
                team=self.team,
                table_name="orders",
                field_name="doubled",
                expression="amount * 2",
                connection_id=source.pk,
            )
        star = {"kind": "HogQLQuery", "query": "SELECT * FROM orders", "connectionId": str(source.pk)}
        enabled_flags = {CONNECTION_MODELS_FEATURE_FLAG, "hogql-warehouse-access-control"}

        with (
            patch("posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key in enabled_flags),
            patch.object(DataWarehouseSavedQuery, "schedule_materialization") as schedule_materialization,
        ):
            saved = self._save_view_on_connection(source, "SELECT id FROM orders" if materialized else star["query"])
            DataWarehouseSavedQuery.objects.filter(id=saved.json()["id"]).update(is_materialized=materialized)
            log_in_with_access_to_source(self, source, "editor")
            AccessControl.objects.create(
                team=self.team,
                resource="warehouse_view",
                resource_id=str(expression.id),
                organization_member=OrganizationMembership.objects.get(user__email="member@example.com"),
                access_level="none",
            )
            if materialized:
                response = self._update_view_on_connection(saved, {"query": star, "types": [["id", "Int64"]]})
            else:
                response = self.client.post(
                    f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved.json()['id']}/materialize"
                )

        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(schedule_materialization.called)

    @parameterized.expand(
        [
            ("create", "create", True, 403),
            ("update", "update", True, 403),
            ("delete", "delete", True, 403),
            ("create_on_a_connection_without_builds", "create", False, 201),
        ]
    )
    def test_a_source_viewer_cannot_change_expressions_on_a_connection_that_builds_views(
        self, _name: str, action: str, view_materialization_enabled: bool, expected_status: int
    ) -> None:
        source = self._direct_postgres_source_with_orders(view_materialization_enabled=view_materialization_enabled)
        with team_scope(self.team.id):
            expression = DataWarehouseExpression.objects.create(
                team=self.team,
                table_name="orders",
                field_name="doubled",
                expression="amount * 2",
                connection_id=source.pk,
            )
        log_in_with_access_to_source(self, source, "viewer")
        expressions_url = f"/api/environments/{self.team.id}/warehouse_expressions/"
        requests = {
            "create": lambda: self.client.post(
                expressions_url,
                {
                    "table_name": "orders",
                    "field_name": "tripled",
                    "expression": "amount * 3",
                    "connection_id": source.pk,
                },
            ),
            "update": lambda: self.client.patch(f"{expressions_url}{expression.id}/", {"expression": "amount * 3"}),
            "delete": lambda: self.client.delete(f"{expressions_url}{expression.id}/"),
        }

        with patch(
            "posthoganalytics.feature_enabled",
            side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG,
        ):
            response = requests[action]()

        self.assertEqual(response.status_code, expected_status, response.content)
        expression.refresh_from_db()
        self.assertEqual((expression.expression, expression.deleted), ("amount * 2", False))

    @parameterized.expand(
        [
            ("to_a_table_the_editor_reads", "editor", "customers", 200),
            ("to_a_table_the_editor_is_denied", "editor", "secrets", 403),
            ("by_a_source_viewer", "viewer", "customers", 403),
            ("deleted_by_a_source_editor", "editor", None, 204),
            ("deleted_by_a_source_viewer", "viewer", None, 403),
        ]
    )
    def test_moving_a_join_that_a_connection_build_reads_is_checked(
        self, _name: str, source_access_level: str, joining_table_name: str | None, expected_status: int
    ) -> None:
        source = self._direct_postgres_source_with_orders(view_materialization_enabled=True)
        tables = {
            name: DataWarehouseTable.objects.create(
                name=name,
                format="Parquet",
                team=self.team,
                external_data_source=source,
                url_pattern="",
                columns={
                    "id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True},
                    "amount": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True},
                },
            )
            for name in ("customers", "secrets")
        }
        with team_scope(self.team.id):
            join = DataWarehouseJoin.objects.create(
                team=self.team,
                source_table_name="orders",
                source_table_key="id",
                joining_table_name="orders",
                joining_table_key="id",
                field_name="match",
            )
        enabled_flags = {CONNECTION_MODELS_FEATURE_FLAG, "hogql-warehouse-access-control"}

        with patch("posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key in enabled_flags):
            saved = self._save_view_on_connection(
                source, "SELECT id, match.amount AS matched_amount FROM orders", columns=("id", "matched_amount")
            )
            DataWarehouseSavedQuery.objects.filter(id=saved.json()["id"]).update(is_materialized=True)
            log_in_with_access_to_source(self, source, source_access_level)
            AccessControl.objects.create(
                team=self.team, resource="warehouse_table", resource_id=str(tables["secrets"].id), access_level="none"
            )
            join_url = f"/api/environments/{self.team.id}/warehouse_view_links/{join.id}/"
            if joining_table_name is None:
                response = self.client.delete(join_url)
            else:
                response = self.client.patch(join_url, {"joining_table_name": joining_table_name})

        self.assertEqual(response.status_code, expected_status, response.content)
        remaining_join = DataWarehouseJoin.objects.filter(id=join.id).exclude(deleted=True).first()
        if expected_status == 403:
            self.assertEqual(remaining_join and remaining_join.joining_table_name, "orders")
        else:
            self.assertEqual(remaining_join and remaining_join.joining_table_name, joining_table_name)

    def test_a_source_viewer_cannot_accept_a_catalog_join_that_changes_a_connection_build(self) -> None:
        source = self._direct_postgres_source_with_orders(view_materialization_enabled=True)
        DataWarehouseTable.objects.create(
            name="orders",
            format="Parquet",
            team=self.team,
            url_pattern="s3://bucket/orders/*",
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}},
        )
        with team_scope(self.team.id):
            join = DataWarehouseJoin.objects.create(
                team=self.team,
                source_table_name="orders",
                source_table_key="id",
                joining_table_name="orders",
                joining_table_key="id",
                field_name="match",
            )
        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            saved = self._save_view_on_connection(
                source, "SELECT id, match.amount AS matched_amount FROM orders", columns=("id", "matched_amount")
            )
            DataWarehouseSavedQuery.objects.filter(id=saved.json()["id"]).update(is_materialized=True)
            join.delete()
            proposal = data_catalog_api.propose_relationship(
                team=self.team,
                user=self.user,
                source_table_name="orders",
                source_table_key="id",
                joining_table_name="orders",
                joining_table_key="id",
                field_name="match",
            )
            log_in_with_access_to_source(self, source, "viewer")
            with patch("products.data_catalog.backend.logic.relationships.execute_hogql_query"):
                response = self.client.post(
                    f"/api/environments/{self.team.id}/data_catalog/relationship_proposals/{proposal.id}/accept/"
                )

        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(DataWarehouseJoin.objects.filter(team=self.team, field_name="match").exists())

    @parameterized.expand(
        [
            ("resume_by_a_source_editor", "resume", "editor", 200, True),
            ("resume_by_a_source_viewer", "resume", "viewer", 403, False),
            ("resume_schedules_by_a_source_viewer", "resume_schedules", "viewer", 202, False),
            ("node_resume_by_a_source_viewer", "node_resume", "viewer", 403, False),
        ]
    )
    def test_resuming_a_suspended_connection_view_needs_edit_access_on_its_source(
        self, _name: str, endpoint: str, source_access_level: str, expected_status: int, resumes: bool
    ) -> None:
        source = self._direct_postgres_source_with_orders(view_materialization_enabled=True)

        with patch(
            "posthoganalytics.feature_enabled",
            side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG,
        ):
            view_id = self._save_view_on_connection(source, "SELECT id FROM orders WHERE id > 1").json()["id"]
            DataWarehouseSavedQuery.objects.filter(id=view_id).update(is_materialized=True)
            node = Node.objects.get(team=self.team, saved_query_id=view_id)
            node.type = NodeType.MAT_VIEW
            mark_node_suspended(node, engine="clickhouse", reason="boom", job_id=str(uuid.uuid4()))
            node.save()
            log_in_with_access_to_source(self, source, source_access_level)
            resume_requests = {
                "resume": lambda: self.client.post(
                    f"/api/environments/{self.team.id}/warehouse_saved_queries/{view_id}/resume/"
                ),
                "resume_schedules": lambda: self.client.post(
                    f"/api/environments/{self.team.id}/warehouse_saved_queries/resume_schedules/",
                    {"view_ids": [view_id]},
                    format="json",
                ),
                "node_resume": lambda: self.client.post(
                    f"/api/environments/{self.team.id}/data_modeling_nodes/{node.id}/resume/"
                ),
            }
            response = resume_requests[endpoint]()

        node.refresh_from_db()
        self.assertEqual(response.status_code, expected_status, response.content)
        self.assertEqual(suspension_state(node) == {}, resumes)

    def _link_built_table(self, source: ExternalDataSource, view_id: str) -> None:
        built_table = DataWarehouseTable.objects.create(
            name="posthog_models.paid_orders",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            url_pattern="direct://postgres",
            options={"direct_postgres_schema": "posthog_models", "direct_postgres_table": "paid_orders"},
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}},
        )
        DataWarehouseSavedQuery.objects.filter(id=view_id).update(table=built_table, is_materialized=True)

    @parameterized.expand(
        [
            ("plain_upstream", False, "paid_orders"),
            ("built_upstream", True, "paid_orders"),
            ("built_upstream_by_its_models_name", True, "models.paid_orders"),
        ]
    )
    def test_views_on_a_direct_connection_are_in_its_schema_autocomplete_and_lineage(
        self, _name: str, upstream_built: bool, upstream_reference: str
    ) -> None:
        source = self._direct_postgres_source_with_orders()

        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            upstream = self._save_view_on_connection(source, "SELECT id FROM orders WHERE id > 1")
            if upstream_built:
                self._link_built_table(source, upstream.json()["id"])
            downstream = self._save_view_on_connection(
                source, f"SELECT id FROM {upstream_reference}", name="big_orders"
            )
            schema = cast(
                DatabaseSchemaQueryResponse,
                process_query_model(self.team, DatabaseSchemaQuery(connectionId=str(source.pk))),
            )
            typed = "SELECT * FROM paid"
            autocomplete = cast(
                HogQLAutocompleteResponse,
                process_query_model(
                    self.team,
                    HogQLAutocomplete(
                        query=typed,
                        language=HogLanguage.HOG_QL,
                        startPosition=len(typed),
                        endPosition=len(typed),
                        connectionId=str(source.pk),
                    ),
                    user=self.user,
                ),
            )

        self.assertEqual((upstream.status_code, downstream.status_code), (201, 201), downstream.content)
        self.assertEqual(
            (schema.tables["paid_orders"].type, list(schema.tables["paid_orders"].fields)), ("view", ["id"])
        )
        self.assertNotIn("posthog_models.paid_orders", schema.tables)
        self.assertIn("paid_orders", [suggestion.label for suggestion in autocomplete.suggestions])
        self.assertEqual(
            {
                (edge.source.name, edge.target.name)
                for edge in Edge.objects.filter(team=self.team).select_related("source", "target")
            },
            {("shop.orders", "paid_orders"), ("paid_orders", "big_orders")},
        )

    @parameterized.expand([("a_table_the_caller_reads", False), ("a_table_the_caller_is_denied", True)])
    def test_a_table_that_takes_a_connection_views_name_hides_the_view_for_the_caller_and_the_build(
        self, _name: str, table_denied: bool
    ) -> None:
        source = self._direct_postgres_source_with_orders()
        enabled_flags = {CONNECTION_MODELS_FEATURE_FLAG, "hogql-warehouse-access-control"}

        with patch("posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key in enabled_flags):
            saved = self._save_view_on_connection(source, "SELECT id FROM orders WHERE id > 1")
            table = DataWarehouseTable.objects.create(
                name="paid_orders",
                format="Parquet",
                team=self.team,
                external_data_source=source,
                url_pattern="",
                columns={"secret": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}},
            )
            if table_denied:
                self.organization.available_product_features = [
                    {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
                ]
                self.organization.save()
                OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
                    level=OrganizationMembership.Level.MEMBER
                )
                AccessControl.objects.create(
                    team=self.team, resource="warehouse_table", resource_id=str(table.id), access_level="none"
                )
            caller_catalog = Database.create_for(team=self.team, user=self.user, connection_id=str(source.pk))
            build_catalog = Database.create_for(
                team=self.team, connection_id=str(source.pk), bypass_warehouse_access_control=True
            )

        self.assertEqual(saved.status_code, 201, saved.content)
        self.assertNotIsInstance(build_catalog.get_table("paid_orders"), HogQLSavedQuery)
        self.assertEqual(caller_catalog.has_table("paid_orders"), not table_denied)
        if not table_denied:
            self.assertNotIsInstance(caller_catalog.get_table("paid_orders"), HogQLSavedQuery)

    def test_editing_a_connection_view_to_read_a_table_the_editor_is_denied_is_refused(self) -> None:
        source = self._direct_postgres_source_with_orders()
        enabled_flags = {CONNECTION_MODELS_FEATURE_FLAG, "hogql-warehouse-access-control"}

        with patch("posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key in enabled_flags):
            saved = self._save_view_on_connection(source, "SELECT 1 AS id")
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
                level=OrganizationMembership.Level.MEMBER
            )
            AccessControl.objects.create(
                team=self.team,
                resource="warehouse_table",
                resource_id=str(DataWarehouseTable.objects.get(external_data_source=source, name="orders").id),
                access_level="none",
            )
            edited = self._update_view_on_connection(
                saved,
                {
                    "query": {"kind": "HogQLQuery", "query": "SELECT id FROM orders", "connectionId": str(source.pk)},
                    "types": [["id", "Int64"]],
                },
            )

        self.assertEqual(edited.status_code, 400, edited.content)
        self.assertEqual(DataWarehouseSavedQuery.objects.get(pk=saved.json()["id"]).query, saved.json()["query"])

    def test_a_built_connection_view_keeps_its_table_hidden_when_the_flag_is_off(self) -> None:
        source = self._direct_postgres_source_with_orders()
        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            upstream = self._save_view_on_connection(source, "SELECT id FROM orders WHERE id > 1")
        self._link_built_table(source, upstream.json()["id"])

        schema = cast(
            DatabaseSchemaQueryResponse,
            process_query_model(self.team, DatabaseSchemaQuery(connectionId=str(source.pk))),
        )

        self.assertNotIn("posthog_models.paid_orders", schema.tables)
        self.assertNotIn("paid_orders", schema.tables)

    @parameterized.expand(
        [
            ("posthog_table", {}, "SELECT orders.id FROM orders JOIN events ON events.event = 'x'"),
            (
                "introspected_function",
                {"connection_metadata": {"available_functions": ["setval"]}},
                "SELECT setval('orders_id_seq', 1) AS id FROM orders",
            ),
            ("placeholder_expression", {}, "SELECT {1 + 2} AS id FROM orders"),
            (
                "introspected_window_function",
                {"connection_metadata": {"available_functions": ["audit_agg"]}},
                "SELECT audit_agg(id) OVER () AS id FROM orders",
            ),
        ]
    )
    def test_a_view_on_a_direct_connection_is_refused(self, _name: str, source_fields: dict, sql: str) -> None:
        source = self._direct_postgres_source_with_orders(**source_fields)

        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            response = self._save_view_on_connection(source, sql)

        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(DataWarehouseSavedQuery.objects.filter(team=self.team, name="paid_orders").exists())

    @parameterized.expand(
        [
            (
                "more_columns_than_a_postgres_table_holds",
                tuple(f"c{i}" for i in range(MAX_CLIENT_TYPE_COLUMNS + 1)),
                "Int64",
            ),
            ("a_column_name_longer_than_postgres_allows", ("c" * 64,), "Int64"),
            ("a_column_type_no_connection_reports", ("id",), "Array(" * 20 + "String" + ")" * 20),
        ]
    )
    def test_a_view_on_a_direct_connection_with_columns_a_postgres_table_cannot_hold_is_refused(
        self, _name: str, columns: tuple[str, ...], column_type: str
    ) -> None:
        source = self._direct_postgres_source_with_orders()

        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            response = self._save_view_on_connection(source, "SELECT 1 AS id", columns=columns, column_type=column_type)

        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(DataWarehouseSavedQuery.objects.filter(team=self.team, name="paid_orders").exists())

    def test_a_view_on_a_synced_connection_queried_live_is_refused(self) -> None:
        source = self._direct_postgres_source_with_orders(
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE, direct_query_enabled=True
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="orders",
            should_sync=True,
            sync_type_config={
                "schema_metadata": {"columns": [{"name": "id", "data_type": "integer", "is_nullable": False}]}
            },
        )

        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            response = self._save_view_on_connection(source, "SELECT id FROM orders")

        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(DataWarehouseSavedQuery.objects.filter(team=self.team, name="paid_orders").exists())

    @parameterized.expand([("create",), ("rename",), ("rename_with_the_flag_off",), ("rename_plan",)])
    def test_a_view_on_a_direct_connection_cannot_take_the_name_of_a_table_on_it(self, action: str) -> None:
        source = self._direct_postgres_source_with_orders()
        DataWarehouseTable.objects.create(
            name="public.accounts",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            url_pattern="",
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}},
        )
        enabled_flags = {CONNECTION_MODELS_FEATURE_FLAG}

        with patch("posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key in enabled_flags):
            if action == "create":
                response = self._save_view_on_connection(source, "SELECT 42 AS id", name="public.accounts")
            elif action == "rename":
                saved = self._save_view_on_connection(source, "SELECT 42 AS id")
                response = self._update_view_on_connection(saved, {"name": "public.accounts"})
            elif action == "rename_with_the_flag_off":
                saved = self._save_view_on_connection(source, "SELECT 42 AS id")
                enabled_flags.clear()
                response = self._update_view_on_connection(saved, {"name": "public.accounts"})
            else:
                saved = self._save_view_on_connection(source, "SELECT 42 AS id")
                response = self.client.post(
                    f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved.json()['id']}/rename_plan/",
                    {"name": "public.accounts"},
                )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(DataWarehouseSavedQuery.objects.filter(team=self.team, name="public.accounts").exists())

    @parameterized.expand([("rename",), ("rename_plan",)])
    def test_renaming_a_connection_view_needs_access_to_its_connection(self, action: str) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        source = self._direct_postgres_source_with_orders()
        DataWarehouseTable.objects.create(
            name="public.accounts",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            url_pattern="",
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}},
        )
        editor = self._create_user("editor@example.com")
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=str(source.pk),
            organization_member=OrganizationMembership.objects.get(user=editor, organization=self.organization),
            access_level="none",
        )

        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            saved = self._save_view_on_connection(source, "SELECT 42 AS id")
            self.client.force_login(editor)
            if action == "rename":
                response = self._update_view_on_connection(saved, {"name": "public.accounts"})
            else:
                response = self.client.post(
                    f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved.json()['id']}/rename_plan/",
                    {"name": "public.accounts"},
                )

        self.assertEqual(response.status_code, 403, response.content)

    def test_a_view_on_a_direct_connection_cannot_move_to_another_connection(self) -> None:
        source = self._direct_postgres_source_with_orders()
        other_source = self._direct_postgres_source_with_orders(prefix="archive")

        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            saved = self._save_view_on_connection(source, "SELECT id FROM orders")
            moved = self._update_view_on_connection(
                saved,
                {
                    "query": {
                        "kind": "HogQLQuery",
                        "query": "SELECT id FROM orders",
                        "connectionId": str(other_source.pk),
                    },
                    "types": [["id", "Int64"]],
                },
            )

        self.assertEqual(moved.status_code, 400, moved.content)
        self.assertEqual(
            DataWarehouseSavedQuery.objects.get(pk=saved.json()["id"]).engine.connection_id, str(source.pk)
        )

    @parameterized.expand(
        [("unused_column", "id", 200, None), ("used_column", "amount", 400, BREAKING_COLUMN_CHANGE_CODE)]
    )
    def test_removing_a_column_from_a_connection_view_checks_its_dependents(
        self, _name: str, downstream_column: str, expected_status: int, expected_code: str | None
    ) -> None:
        source = self._direct_postgres_source_with_orders()

        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            upstream = self._save_view_on_connection(source, "SELECT id, amount FROM orders", columns=("id", "amount"))
            self._save_view_on_connection(
                source, f"SELECT {downstream_column} FROM paid_orders", name="big_orders", columns=(downstream_column,)
            )
            response = self._update_view_on_connection(
                upstream,
                {
                    "query": {"kind": "HogQLQuery", "query": "SELECT id FROM orders", "connectionId": str(source.pk)},
                    "types": [["id", "Int64"]],
                },
            )

        self.assertEqual((response.status_code, response.json().get("code")), (expected_status, expected_code))

    def test_renaming_a_connection_view_that_another_reads_needs_a_plan(self) -> None:
        source = self._direct_postgres_source_with_orders()

        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            upstream = self._save_view_on_connection(source, "SELECT id FROM orders")
            self._save_view_on_connection(source, "SELECT id FROM paid_orders", name="big_orders")
            response = self._update_view_on_connection(upstream, {"name": "settled_orders"})

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(DataWarehouseSavedQuery.objects.get(pk=upstream.json()["id"]).name, "paid_orders")

    def test_a_rename_plan_on_a_connection_ignores_views_on_another_connection(self) -> None:
        source = self._direct_postgres_source_with_orders()
        other_source = self._direct_postgres_source_with_orders(prefix="archive")

        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            upstream = self._save_view_on_connection(source, "SELECT id FROM orders")
            self._save_view_on_connection(source, "SELECT id FROM paid_orders", name="big_orders")
            DataWarehouseTable.objects.create(
                name="big_orders",
                format="Parquet",
                team=self.team,
                external_data_source=other_source,
                url_pattern="",
                columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}},
            )
            unrelated = self._save_view_on_connection(
                other_source,
                "WITH settled_orders AS (SELECT 1 AS id) SELECT id FROM big_orders",
                name="archived_orders",
            )
            plan = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{upstream.json()['id']}/rename_plan/",
                {"name": "settled_orders"},
            )

        self.assertEqual(unrelated.status_code, 201, unrelated.content)
        self.assertEqual(plan.status_code, 200, plan.content)
        self.assertEqual(
            ([dependent["name"] for dependent in plan.json()["dependents"]], plan.json()["blocked"]),
            (["big_orders"], []),
        )

    def test_a_rename_plan_does_not_ask_for_the_flag_once_per_view_that_mentions_the_name(self) -> None:
        source = self._direct_postgres_source_with_orders()
        other_source = self._direct_postgres_source_with_orders(prefix="archive")
        flag_checks: list[str] = []

        def connection_models_flag(key: str, *_: Any, **__: Any) -> bool:
            flag_checks.append(key)
            return key == CONNECTION_MODELS_FEATURE_FLAG

        def connection_flag_checks_for_a_plan() -> int:
            flag_checks.clear()
            plan = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{upstream.json()['id']}/rename_plan/",
                {"name": "settled_orders"},
            )
            self.assertEqual(plan.status_code, 200, plan.content)
            return flag_checks.count(CONNECTION_MODELS_FEATURE_FLAG)

        with patch("posthoganalytics.feature_enabled", side_effect=connection_models_flag):
            upstream = self._save_view_on_connection(source, "SELECT id FROM orders")
            checks_with_no_other_views = connection_flag_checks_for_a_plan()
            for index in range(3):
                DataWarehouseSavedQuery.objects.create(
                    team=self.team,
                    name=f"archived_orders_{index}",
                    query={
                        "kind": "HogQLQuery",
                        "query": "SELECT 1 FROM paid_orders",
                        "connectionId": str(other_source.pk),
                    },
                )
            checks_with_other_views = connection_flag_checks_for_a_plan()

        self.assertEqual(checks_with_other_views, checks_with_no_other_views)

    def test_views_on_connections_with_one_prefix_read_separate_source_nodes(self) -> None:
        sources = {
            name: self._direct_postgres_source_with_orders() for name in ("paid_orders", "big_orders", "late_orders")
        }

        with patch(
            "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
        ):
            for name, source in sources.items():
                self._save_view_on_connection(source, "SELECT id FROM orders", name=name)

        parents = {
            edge.target.name: edge.source.properties["warehouse_table_id"]
            for edge in Edge.objects.filter(team=self.team).select_related("source", "target")
        }
        self.assertEqual(
            parents,
            {
                name: str(DataWarehouseTable.objects.get(external_data_source=source).id)
                for name, source in sources.items()
            },
        )

    @parameterized.expand(
        [
            ("rename", {"name": "occupancy_report"}),
            ("query_edit", {"query": {"kind": "HogQLQuery", "query": "SELECT 2 AS x FROM hub_occupancy"}}),
        ]
    )
    def test_saving_a_view_that_reads_a_connection_view_names_it(self, _name: str, body: dict) -> None:
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="hub_occupancy",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS x", "connectionId": str(uuid.uuid4())},
            columns={"x": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}},
        )
        reader = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="hub_report",
            query={"kind": "HogQLQuery", "query": "SELECT x FROM hub_occupancy"},
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{reader.id}", body, format="json"
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("This view reads 'hub_occupancy'.", response.json()["detail"])
        self.assertIn("direct connection", response.json()["detail"])

    @parameterized.expand(
        [
            ("not_select", "SHOW SCHEMAS", True, [["x", "Int64"]], "read-only SELECT"),
            ("flag_off", "SELECT 1 AS x", False, [["x", "Int64"]], "not enabled"),
            ("no_types", "SELECT 1 AS x", True, [], "Run the query"),
            ("null_types", "SELECT 1 AS x", True, None, "must be a list"),
            ("short_pair", "SELECT 1 AS x", True, [["x"]], "must be a list"),
        ]
    )
    def test_create_raw_managed_trino_view_refused(
        self, _case: str, sql: str, flag_enabled: bool, types: list[list[str]] | None, expected_detail: str
    ) -> None:
        with patch("posthoganalytics.feature_enabled", return_value=flag_enabled):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/",
                {
                    "name": "trino_view",
                    "query": {
                        "kind": "HogQLQuery",
                        "query": sql,
                        "executionTarget": "managed_trino",
                        "sendRawQuery": True,
                    },
                    "types": types,
                },
                format="json",
            )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn(expected_detail, response.json()["detail"])
        self.assertFalse(DataWarehouseSavedQuery.objects.filter(team=self.team, name="trino_view").exists())

    @parameterized.expand(
        [
            (f"{engine}_{action}", query, method, path, body, expected_detail)
            for engine, query, expected_detail in [
                (
                    "raw_trino",
                    {
                        "query": 'SELECT * FROM "warehouse_catalog".production.hub_occupancy',
                        "executionTarget": "managed_trino",
                        "sendRawQuery": True,
                    },
                    "raw Trino SQL cannot be materialized",
                ),
                (
                    "connection",
                    {"query": "SELECT * FROM hub_occupancy", "connectionId": str(uuid.uuid4())},
                    "direct connection cannot be materialized",
                ),
            ]
            for action, method, path, body in [
                ("run", "post", "run/", {}),
                ("schedule", "patch", "", {"sync_frequency": "24hour"}),
            ]
        ]
    )
    def test_view_off_posthog_engines_never_reaches_the_dag(
        self, _case: str, query: dict, method: str, path: str, body: dict, expected_detail: str
    ) -> None:
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="off_engine_view", query={"kind": "HogQLQuery", **query}
        )
        response = getattr(self.client, method)(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{view.id}/{path}", body, format="json"
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn(expected_detail, response.json()["detail"])
        self.assertFalse(Node.objects.filter(saved_query=view).exists())

    @parameterized.expand(
        [("ui", {}), ("mcp", {"HTTP_X_POSTHOG_CLIENT": "mcp"}), ("api", {"HTTP_USER_AGENT": "test-api-client"})]
    )
    @patch("products.data_warehouse.backend.presentation.views.saved_query.editing.report_user_action")
    def test_create_and_update_report_user_action(
        self, _source: str, headers: dict[str, str], mock_report_user_action: mock.Mock
    ) -> None:
        self.client.credentials(**headers)
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()

        mock_report_user_action.assert_called_once()
        args, kwargs = mock_report_user_action.call_args
        self.assertEqual(args[0], self.user)
        self.assertEqual(args[1], "view created")
        self.assertEqual(
            args[2],
            {
                "saved_query_id": saved_query["id"],
                "origin": "data_warehouse",
                "is_materialized": False,
                "has_warehouse_tables": False,
                "has_description": False,
                "sync_frequency": None,
            },
        )
        self.assertEqual(kwargs["team"], self.team)

        mock_report_user_action.reset_mock()
        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}/",
            {
                "name": "event_view_renamed",
                "query": {"kind": "HogQLQuery", "query": "select event as event from events LIMIT 10"},
                "edited_history_id": saved_query["latest_history_id"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)

        mock_report_user_action.assert_called_once()
        args, _ = mock_report_user_action.call_args
        self.assertEqual(args[1], "view updated")
        self.assertEqual(
            args[2],
            {
                "saved_query_id": saved_query["id"],
                "origin": "data_warehouse",
                "is_materialized": False,
                "has_warehouse_tables": False,
                "query_changed": True,
                "name_changed": True,
                "description_changed": False,
                "sync_frequency": None,
                "soft_update": False,
                "breaking_column_change_acknowledged": False,
                "removed_column_count": 0,
                "affected_downstream_view_count": 0,
            },
        )

    @patch("products.data_warehouse.backend.presentation.views.saved_query.editing.report_user_action")
    def test_serializer_update_does_not_report_user_action_without_opt_in(
        self, mock_report_user_action: mock.Mock
    ) -> None:
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="internal_view",
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
            origin=DataWarehouseSavedQuery.Origin.DATA_WAREHOUSE,
        )
        request = Request(
            APIRequestFactory().patch("/", {"description": "Internal update"}, format="json"), parsers=[JSONParser()]
        )
        request.user = self.user
        serializer = DataWarehouseSavedQuerySerializer(
            view,
            data={"description": "Internal update"},
            partial=True,
            context={"request": request, "team_id": self.team.id, "get_team": lambda: self.team},
        )
        with team_scope(self.team.id):
            serializer.is_valid(raise_exception=True)
            serializer.save()
            self.assertEqual(view.column_annotations.get(column_name="").description, "Internal update")
        mock_report_user_action.assert_not_called()

    @parameterized.expand([DataWarehouseSavedQuery.Origin.ENDPOINT, DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET])
    @patch("products.data_warehouse.backend.presentation.views.saved_query.editing.report_user_action")
    def test_update_generated_view_does_not_report_user_action(
        self, origin: str, mock_report_user_action: mock.Mock
    ) -> None:
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="generated_view",
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
            origin=origin,
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/warehouse_saved_queries/{view.id}/",
            {"description": "Updated description"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        mock_report_user_action.assert_not_called()

    @parameterized.expand(
        [
            ("patch_query", "patch", "", {"query": {"kind": "HogQLQuery", "query": "SELECT 2 AS a"}}),
            ("patch_name", "patch", "", {"name": "renamed_endpoint_view"}),
            ("patch_sync_frequency", "patch", "", {"sync_frequency": "never"}),
            ("patch_is_test", "patch", "", {"is_test": True}),
            ("upsert_query", "upsert", "", {"query": {"kind": "HogQLQuery", "query": "SELECT 2 AS a"}}),
            ("delete", "delete", "", None),
            ("materialize", "post", "materialize/", {}),
            ("revert_materialization", "post", "revert_materialization/", {}),
        ]
    )
    def test_endpoint_view_refuses_warehouse_writes(
        self, _case: str, method: str, action: str, body: dict[str, Any] | None
    ) -> None:
        self.user.is_staff = True
        self.user.save()
        table = DataWarehouseTable.objects.create(
            team=self.team, name="endpoint_view_table", format="Parquet", url_pattern="https://example.com/x"
        )
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="endpoint_view",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS a"},
            origin=DataWarehouseSavedQuery.Origin.ENDPOINT,
            table=table,
            is_materialized=True,
        )
        list_url = f"/api/environments/{self.team.id}/warehouse_saved_queries/"
        detail_url = f"{list_url}{view.id}/"
        edit = {**(body or {}), "types": [["a", "Int64"]], "edited_history_id": str(view.query_revision)}

        if method == "patch":
            response = self.client.patch(detail_url, edit, format="json")
        elif method == "upsert":
            response = self.client.post(list_url, {"name": view.name, **edit}, format="json")
        elif method == "delete":
            response = self.client.delete(detail_url)
        else:
            response = self.client.post(f"{detail_url}{action}", body, format="json")

        self.assertEqual(response.status_code, 400, response.content)
        view.refresh_from_db()
        self.assertEqual(view.name, "endpoint_view")
        self.assertEqual(view.query, {"kind": "HogQLQuery", "query": "SELECT 1 AS a"})
        self.assertFalse(view.deleted)
        self.assertFalse(view.is_test)
        self.assertTrue(view.is_materialized)
        self.assertEqual(view.table_id, table.id)

    @patch(
        "products.data_warehouse.backend.presentation.views.saved_query.editing.report_user_action",
        side_effect=Exception("capture failed"),
    )
    def test_create_and_update_succeed_when_analytics_fails(self, _mock_report_user_action) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}/",
            {"name": "event_view_renamed"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(DataWarehouseSavedQuery.objects.get(id=saved_query["id"]).name, "event_view_renamed")

    def test_create_and_update_resolve_allowed_materialization_system_tables(self) -> None:
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "account_activity",
                "query": {
                    "kind": "HogQLQuery",
                    "query": """
                        SELECT
                            id,
                            feature_requests.count AS feature_request_count,
                            email_threads.count AS email_thread_count
                        FROM system.accounts
                        LIMIT 1
                    """,
                },
            },
        )
        self.assertEqual(create_response.status_code, 201, create_response.content)

        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/warehouse_saved_queries/{create_response.json()['id']}",
            {
                "query": {
                    "kind": "HogQLQuery",
                    "query": """
                        SELECT
                            id,
                            name,
                            feature_requests.count AS feature_request_count,
                            email_threads.count AS email_thread_count
                        FROM system.accounts
                        LIMIT 1
                    """,
                },
                "edited_history_id": create_response.json()["latest_history_id"],
            },
        )
        self.assertEqual(update_response.status_code, 200, update_response.content)

    @patch("products.data_warehouse.backend.presentation.views.saved_query.editing.report_user_action")
    def test_upsert(self, mock_report_user_action: mock.Mock) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201)
        mock_report_user_action.reset_mock()

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
                "soft_update": True,
            },
        )
        self.assertEqual(response.status_code, 200)
        mock_report_user_action.assert_called_once()
        self.assertEqual(mock_report_user_action.call_args.args[1], "view updated")

    def test_materialize_view(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )

        assert response.status_code == 201
        saved_query_id = response.data["id"]
        assert saved_query_id is not None

        with patch.object(DataWarehouseSavedQuery, "schedule_materialization") as schedule_materialization:
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}/materialize",
            )

            assert response.status_code == 200

            saved_query = DataWarehouseSavedQuery.objects.get(id=saved_query_id)

            assert saved_query.is_materialized is True
            assert schedule_materialization.call_args.kwargs["frequency_target"] == timedelta(hours=24)

    def test_materialize_action_idempotent(self):
        """Test that the materialize action is idempotent and can be called multiple times"""
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )

        assert response.status_code == 201
        saved_query_id = response.data["id"]
        assert saved_query_id is not None

        with patch.object(DataWarehouseSavedQuery, "schedule_materialization") as schedule_materialization:
            for _ in range(2):
                response = self.client.post(
                    f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}/materialize",
                )

                assert response.status_code == 200

        saved_query = DataWarehouseSavedQuery.objects.get(id=saved_query_id)
        assert saved_query.is_materialized is True
        assert schedule_materialization.call_args.kwargs["frequency_target"] == timedelta(hours=24)

    def test_materialize_leaves_nothing_persisted_when_the_frequency_is_rejected(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        assert response.status_code == 201
        saved_query_id = response.data["id"]

        with patch.object(
            DataWarehouseSavedQuery,
            "schedule_materialization",
            side_effect=UnsatisfiableFrequencyError(
                "Requested freshness (1day) is less frequent than a downstream consumer requires "
                "(tightest downstream target: 15min)"
            ),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}/materialize",
            )

        assert response.status_code == 400

        saved_query = DataWarehouseSavedQuery.objects.get(id=saved_query_id)
        assert saved_query.is_materialized is False

    def test_materialize_honors_a_requested_sync_frequency(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        assert response.status_code == 201
        saved_query_id = response.data["id"]

        with patch.object(DataWarehouseSavedQuery, "schedule_materialization") as schedule_materialization:
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}/materialize",
                {"sync_frequency": "1hour"},
            )

        assert response.status_code == 200
        assert schedule_materialization.call_args.kwargs["frequency_target"] == timedelta(hours=1)

    def test_materialize_rejects_an_unusable_sync_frequency(self):
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="event_view",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            created_by=self.user,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/materialize",
            {"sync_frequency": "every other tuesday"},
        )

        assert response.status_code == 400
        saved_query.refresh_from_db()
        assert saved_query.is_materialized is False

    def test_materialize_action_with_managed_viewset_fails(self):
        """Test that materializing a managed viewset query fails"""
        managed_viewset = DataWarehouseManagedViewSet.objects.create(
            team=self.team,
            kind=DataWarehouseManagedViewSetKind.REVENUE_ANALYTICS,
        )

        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="managed_view",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            managed_viewset=managed_viewset,
            created_by=self.user,
        )

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/materialize",
            )

            assert response.status_code == 400
            assert response.json()["detail"] == "Cannot materialize a query from a managed viewset."

    def test_create_with_types(self):
        with patch.object(DataWarehouseSavedQuery, "get_columns") as mock_get_columns:
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/",
                {
                    "name": "event_view",
                    "query": {
                        "kind": "HogQLQuery",
                        "query": "select event as event from events LIMIT 100",
                    },
                    "types": [["event", "Nullable(String)"]],
                },
            )
            assert response.status_code == 201
            saved_query = response.json()
            assert saved_query["name"] == "event_view"
            assert saved_query["columns"] == [
                {
                    "key": "event",
                    "name": "event",
                    "type": "string",
                    "schema_valid": True,
                    "fields": None,
                    "table": None,
                    "chain": None,
                    "description": None,
                }
            ]

            mock_get_columns.assert_not_called()

    def test_column_order_survives_postgres_roundtrip(self):
        # Columns are stored in a jsonb object, which does not preserve key insertion order. Names
        # are chosen so jsonb reorders them (by length then bytes -> a, mm, zebra) away from the
        # SELECT order (zebra, mm, a). A fresh GET must still return SELECT order via column_order.
        select_order = ["zebra", "mm", "a"]
        create = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "ordered_view",
                "query": {"kind": "HogQLQuery", "query": "select 1 as zebra, 2 as mm, 3 as a"},
                "types": [[name, "Int64"] for name in select_order],
            },
        )
        assert create.status_code == 201, create.json()
        view_id = create.json()["id"]

        # Refetch from Postgres so the assertion runs against the persisted jsonb, not the
        # in-memory instance whose dict order is trivially preserved.
        get = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/{view_id}/")
        assert get.status_code == 200
        assert [column["name"] for column in get.json()["columns"]] == select_order

        saved_query = DataWarehouseSavedQuery.objects.get(id=view_id)
        assert saved_query.column_order == select_order

    @parameterized.expand(
        [
            (
                "system",
                "system.accounts",
                "The system namespace is reserved for built-in tables. Choose a different view name.",
            ),
            ("models_root", "models", "The models namespace needs a model name, for example models.revenue."),
        ]
    )
    def test_create_rejects_reserved_system_namespace(self, _case: str, name: str, message: str) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": name,
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(
            response.json()["detail"],
            message,
        )

    def test_create_name_overlap_error(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "events",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 400, response.content)

    def test_create_with_query_as_string_returns_validation_error(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view_bad_payload",
                "query": '{"kind": "HogQLQuery", "query": "SELECT 1"}',
            },
            format="json",
        )
        assert response.status_code == 400, response.content
        response_json = response.json()
        assert "JSON object" in response_json.get("detail", "")

    def test_create_with_query_missing_query_key_returns_validation_error(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view_missing_key",
                "query": {"kind": "HogQLQuery"},
            },
            format="json",
        )
        assert response.status_code == 400, response.content

    def test_create_using_placeholders(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "test_1",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select * from events where {filters}",
                },
            },
        )
        assert response.status_code == 400

        response_json = response.json()
        assert "Filters and placeholder expressions are not allowed in views" in response_json["detail"]

    def test_create_using_placeholders_foo_variable(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "test_1",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select * from events where {variables.foo}",
                },
            },
        )
        assert response.status_code == 400

        response_json = response.json()
        assert "Variables like {variables.foo} are not allowed in views" in response_json["detail"]

    def test_create_using_placeholders_custom_expr(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "test_1",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select * from events where {1 + 2}",
                },
            },
        )
        assert response.status_code == 400

        response_json = response.json()
        assert "Filters and placeholder expressions are not allowed in views" in response_json["detail"]

    def test_create_with_malformed_query_returns_validation_error(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "test_malformed",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select * from events *",
                },
            },
        )
        assert response.status_code == 400, response.content
        response_json = response.json()
        assert "Invalid query" in response_json["detail"]

    def test_create_with_jev_saves_without_model_call(self):
        with (
            patch("httpx.AsyncClient.post") as post,
            patch.object(
                HogQLQueryExecutor, "plan_prompt_jev", autospec=True, side_effect=HogQLQueryExecutor.plan_prompt_jev
            ) as plan,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/",
                {
                    "name": "jev_view",
                    "query": {
                        "kind": "HogQLQuery",
                        "query": (
                            "SELECT s.id AS id, jev(s.text, 'Is this a refund request?') AS verdict "
                            "FROM (SELECT toString(uuid) AS id, toString(event) AS text FROM events LIMIT 100) AS s"
                        ),
                    },
                },
            )

        assert response.status_code == 201, response.content
        assert [column["name"] for column in response.json()["columns"]] == ["id", "verdict"]
        post.assert_not_called()
        # Each plan runs the jev source query on ClickHouse, so validation and the column read share one.
        assert plan.call_count == 1

    def test_create_with_jev_over_budget_returns_planner_error(self):
        query = "SELECT jev(toString(event), 'Topic?') AS a, jev(toString(event), 'Tone?') AS b FROM events LIMIT 600"
        with patch("httpx.AsyncClient.post") as post:
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/",
                {"name": "jev_view", "query": {"kind": "HogQLQuery", "query": query}},
            )

        assert response.status_code == 400, response.content
        assert response.json()["detail"].startswith("Invalid query: jev exceeds the query budget")
        post.assert_not_called()

    def test_delete(self):
        query_name = "test_query"
        saved_query = DataWarehouseSavedQuery.objects.create(team=self.team, name=query_name)

        response = self.client.delete(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}",
        )

        assert response.status_code == 204

        saved_query.refresh_from_db()

        assert saved_query.deleted is True
        assert saved_query.deleted_at is not None
        assert saved_query.deleted_name == query_name
        assert saved_query.name.startswith("POSTHOG_DELETED_")

        delete_activity = ActivityLog.objects.get(
            item_id=str(saved_query.id), scope="DataWarehouseSavedQuery", activity="deleted"
        )
        assert cast(dict[str, Any], delete_activity.detail)["name"] == query_name

    def test_a_refused_delete_names_its_dependents_and_links_their_lineage(self):
        dag = DAG.get_or_create_default(self.team)
        view = DataWarehouseSavedQuery.objects.create(team=self.team, name="accounts_view")
        view_node = Node.objects.create(team=self.team, saved_query=view, dag=dag, type=NodeType.VIEW)
        metric_node = Node.objects.create(
            team=self.team,
            dag=dag,
            name="weekly_active_accounts",
            type=NodeType.METRIC,
            metric_id=uuid.uuid4(),
        )
        Edge.objects.create(team=self.team, dag=dag, source=view_node, target=metric_node)

        response = self.client.delete(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{view.id}",
        )

        assert response.status_code == 400, response.content
        body = response.json()
        assert body["detail"] == (
            "Can't delete accounts_view yet. These read from it: weekly_active_accounts (metric). "
            "Update or delete them first."
        )
        assert body["code"] == "has_dependents"
        assert body["extra"] == {"node_id": str(view_node.id)}
        view.refresh_from_db()
        assert view.deleted is not True

    def test_update_folder_assignment(self):
        folder = DataWarehouseSavedQueryFolder.objects.create(
            team=self.team, name="Warehouse ops", created_by=self.user
        )
        saved_query = DataWarehouseSavedQuery.objects.create(team=self.team, name="test_query", created_by=self.user)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/",
            {"folder_id": str(folder.id), "soft_update": True},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        saved_query.refresh_from_db()
        self.assertEqual(saved_query.folder_id, folder.id)

    def test_create_folder_and_list_view_count(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_query_folders/",
            {"name": "Finance"},
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["view_count"], 0)
        folder_id = response.json()["id"]

        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="finance_view",
            folder_id=folder_id,
            created_by=self.user,
        )

        response = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_query_folders/")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()[0]["name"], "Finance")
        self.assertEqual(response.json()[0]["view_count"], 1)

    @parameterized.expand([("deleted_false", False), ("deleted_null", None)])
    def test_delete_folder_deletes_views(self, _name, initial_deleted):
        folder = DataWarehouseSavedQueryFolder.objects.create(team=self.team, name="Deprecated", created_by=self.user)
        first_view = DataWarehouseSavedQuery.objects.create(team=self.team, name="deprecated_a", folder=folder)
        second_view = DataWarehouseSavedQuery.objects.create(team=self.team, name="deprecated_b", folder=folder)
        DataWarehouseSavedQuery.objects.filter(id__in=[first_view.id, second_view.id]).update(deleted=initial_deleted)

        listing = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_query_folders/")
        self.assertEqual(listing.json()[0]["view_count"], 2)

        response = self.client.delete(f"/api/environments/{self.team.id}/warehouse_saved_query_folders/{folder.id}/")

        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(DataWarehouseSavedQueryFolder.objects.filter(id=folder.id).exists())

        first_view.refresh_from_db()
        second_view.refresh_from_db()
        self.assertTrue(first_view.deleted)
        self.assertTrue(second_view.deleted)

    def test_a_refused_folder_delete_destroys_nothing(self):
        folder = DataWarehouseSavedQueryFolder.objects.create(team=self.team, name="Shared", created_by=self.user)
        view_a = DataWarehouseSavedQuery.objects.create(team=self.team, name="view_a", folder=folder)
        view_b = DataWarehouseSavedQuery.objects.create(team=self.team, name="view_b", folder=folder)
        outsider = DataWarehouseSavedQuery.objects.create(team=self.team, name="outsider")
        dag = DAG.objects.create(team=self.team, name="Default")
        node_a = Node.objects.create(team=self.team, dag=dag, name=view_a.name, saved_query=view_a, type=NodeType.VIEW)
        node_b = Node.objects.create(team=self.team, dag=dag, name=view_b.name, saved_query=view_b, type=NodeType.VIEW)
        node_out = Node.objects.create(
            team=self.team, dag=dag, name=outsider.name, saved_query=outsider, type=NodeType.VIEW
        )
        Edge.objects.create(team=self.team, dag=dag, source=node_b, target=node_out)

        response = self.client.delete(f"/api/environments/{self.team.id}/warehouse_saved_query_folders/{folder.id}/")

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("view_b", response.json()["detail"])
        view_a.refresh_from_db()
        view_b.refresh_from_db()
        self.assertFalse(view_a.deleted, "view_a was destroyed although the request was refused")
        self.assertFalse(view_b.deleted)
        self.assertTrue(DataWarehouseSavedQueryFolder.objects.filter(id=folder.id).exists())
        self.assertTrue(Node.objects.filter(id=node_a.id).exists())
        self.assertTrue(Node.objects.filter(id=node_b.id).exists())

    def test_delete_folder_unfiles_endpoint_views(self):
        folder = DataWarehouseSavedQueryFolder.objects.create(team=self.team, name="Endpoints", created_by=self.user)
        endpoint_view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="endpoint_view",
            folder=folder,
            origin=DataWarehouseSavedQuery.Origin.ENDPOINT,
        )

        response = self.client.delete(f"/api/environments/{self.team.id}/warehouse_saved_query_folders/{folder.id}/")

        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(DataWarehouseSavedQueryFolder.objects.filter(id=folder.id).exists())

        endpoint_view.refresh_from_db()
        self.assertFalse(endpoint_view.deleted)
        self.assertIsNone(endpoint_view.folder_id)

    def test_rename_folder(self):
        folder = DataWarehouseSavedQueryFolder.objects.create(team=self.team, name="Finance", created_by=self.user)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_query_folders/{folder.id}/",
            {"name": "Revenue"},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        folder.refresh_from_db()
        self.assertEqual(folder.name, "Revenue")

    def test_rename_folder_rejects_duplicate_name(self):
        DataWarehouseSavedQueryFolder.objects.create(team=self.team, name="Finance", created_by=self.user)
        folder = DataWarehouseSavedQueryFolder.objects.create(team=self.team, name="Revenue", created_by=self.user)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_query_folders/{folder.id}/",
            {"name": "Finance"},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("A folder with this name already exists.", str(response.json()))

    def test_listing_deleted_queries(self):
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="deleted_saved_query",
            query={
                "kind": "HogQLQuery",
                "query": "select event as event from events LIMIT 100",
            },
            deleted=True,
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="saved_query",
            query={
                "kind": "HogQLQuery",
                "query": "select event as event from events LIMIT 100",
            },
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
        )

        assert response.status_code == 200
        json = response.json()

        assert json["count"] == 1

    def test_listing_many_queries(self):
        for i in range(150):
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=f"saved_query_{i}",
                query={
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            )

        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
        )

        assert response.status_code == 200
        json = response.json()

        assert json["count"] == 150
        assert len(json["results"]) == 150

    @parameterized.expand([True, False])
    def test_list_request_reads_neither_the_sql_body_nor_the_activity_log(self, include_columns: bool):
        # The list page returns column metadata, never the SQL body, so reading the body of every
        # view costs a detoast per row. The query-edit activity subquery is dead weight too: only
        # the detail serializer returns `latest_history_id`.
        for name in ("view_a", "view_b"):
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=name,
                query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
                columns={"event": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}},
            )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/",
                {"include_columns": str(include_columns).lower()},
            )

        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(
            [[column["key"] for column in row["columns"]] for row in response.json()["results"]],
            [["event"], ["event"]] if include_columns else [[], []],
        )
        # Every select the request issues has to stay clear of the large columns, not only the
        # page select. The HogQL database build reads the SQL body of every view in the team, so
        # the list action must not build one.
        table = DataWarehouseSavedQuery._meta.db_table
        view_selects = [q["sql"] for q in queries.captured_queries if f'FROM "{table}"' in q["sql"]]
        self.assertTrue(view_selects)
        for sql in view_selects:
            for column in (
                "query",
                "external_tables",
                "incremental_state",
                *(("columns",) if not include_columns else ()),
            ):
                self.assertNotIn(f'"{table}"."{column}"', sql)

        page_selects = [sql for sql in view_selects if f'ORDER BY "{table}"."created_at" DESC' in sql]
        self.assertEqual(len(page_selects), 1, page_selects)
        self.assertNotIn(ActivityLog._meta.db_table, page_selects[0])

    def test_list_rejects_invalid_include_columns(self) -> None:
        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {"include_columns": "sometimes"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["attr"], "include_columns")

    def test_list_reads_folders_through_the_join(self):
        # Both list serializer folder fields resolve through `instance.folder`, so a page of
        # foldered views used to cost one folder select each, up to the 1000-view page size.
        folder = DataWarehouseSavedQueryFolder.objects.create(team=self.team, name="Marketing")
        for name in ("view_a", "view_b", "view_c"):
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=name,
                query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
                folder=folder,
            )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/")

        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual([row["folder_name"] for row in response.json()["results"]], ["Marketing"] * 3)
        folder_table = DataWarehouseSavedQueryFolder._meta.db_table
        folder_selects = [q["sql"] for q in queries.captured_queries if f'FROM "{folder_table}"' in q["sql"]]
        self.assertEqual(folder_selects, [])

    def test_retrieve_does_not_build_a_hogql_database(self):
        # The SQL editor hits this route on every tab open and after every save. A HogQL database
        # build selects every view in the team with its SQL body, and no field the detail
        # serializer returns reads one.
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="view_a",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            columns={"event": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}},
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="view_b",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
        )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/",
            )

        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual([column["key"] for column in response.json()["columns"]], ["event"])
        # The database build is the only reader that selects the team's views ordered by name.
        table = DataWarehouseSavedQuery._meta.db_table
        view_selects = [q["sql"] for q in queries.captured_queries if f'FROM "{table}"' in q["sql"]]
        self.assertTrue(view_selects)
        self.assertEqual([sql for sql in view_selects if f'ORDER BY "{table}"."name"' in sql], [])

    def test_get_deleted_query(self):
        query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="deleted_saved_query",
            query={
                "kind": "HogQLQuery",
                "query": "select event as event from events LIMIT 100",
            },
            deleted=True,
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{query.id}",
        )

        assert response.status_code == 404

    def _create_saved_query_for_frequency_tests(self, name: str = "event_view") -> dict:
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": name,
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201)
        return response.json()

    @parameterized.expand(
        [
            ("24hour", "24hour", timedelta(hours=24)),
            ("never", None, None),
            # Sub-15min cadences are deprecated for saved queries and clamped up to the "15min" floor.
            ("5min", "15min", timedelta(minutes=15)),
        ]
    )
    def test_update_sync_frequency_writes_target_through(
        self, sync_frequency: str, expected_frequency: str | None, expected_target: timedelta | None
    ):
        from products.data_modeling.backend.facade.api import get_declared_target, set_declared_target
        from products.data_modeling.backend.facade.models import Node

        saved_query = self._create_saved_query_for_frequency_tests()
        node = Node.objects.get(saved_query_id=saved_query["id"])
        set_declared_target(node, timedelta(hours=12))
        reconcile_module = "products.data_modeling.backend.logic.schedule_reconcile"

        with (
            patch(f"{reconcile_module}.maybe_reconcile_dag") as reconcile,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {"sync_frequency": sync_frequency},
            )

        self.assertEqual(response.status_code, 200, response.json())
        # the write response must echo the cadence it just stored: an agent that reads back null
        # concludes the update failed and retries it
        self.assertEqual(response.json()["sync_frequency"], expected_frequency)
        node.refresh_from_db()
        self.assertEqual(get_declared_target(node), expected_target)
        reconcile.assert_called_once()

    @parameterized.expand(
        [
            ("24hour", "12:00:00", "1 day, 0:00:00"),
            ("never", "12:00:00", None),
        ]
    )
    def test_sync_frequency_change_on_tiered_v2_is_recorded_in_the_activity_log(
        self, sync_frequency: str, expected_before: str, expected_after: str | None
    ):
        # the cadence lives on the DAG node, so a frequency edit changes no saved-query field:
        # changes_between() returns nothing and log_activity drops an "updated" entry with no
        # changes, leaving the edit with no audit trail at all
        from products.data_modeling.backend.facade.api import set_declared_target
        from products.data_modeling.backend.facade.models import Node

        saved_query = self._create_saved_query_for_frequency_tests()
        node = Node.objects.get(saved_query_id=saved_query["id"])
        set_declared_target(node, timedelta(hours=12))
        reconcile_module = "products.data_modeling.backend.logic.schedule_reconcile"

        with (
            patch(f"{reconcile_module}.maybe_reconcile_dag"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {"sync_frequency": sync_frequency},
            )

        self.assertEqual(response.status_code, 200, response.json())
        log = ActivityLog.objects.get(scope="DataWarehouseSavedQuery", item_id=saved_query["id"], activity="updated")
        detail = cast(dict[str, Any], log.detail)
        frequency_changes = [change for change in detail["changes"] if change["field"] == "sync_frequency_interval"]
        self.assertEqual(len(frequency_changes), 1, detail["changes"])
        self.assertEqual(frequency_changes[0]["before"], expected_before)
        self.assertEqual(frequency_changes[0]["after"], expected_after)

    def test_update_sync_frequency_without_node_is_rejected(self):
        from products.data_modeling.backend.facade.models import Node

        saved_query = self._create_saved_query_for_frequency_tests()
        Node.objects.filter(saved_query_id=saved_query["id"]).delete()
        reconcile_module = "products.data_modeling.backend.logic.schedule_reconcile"

        with (
            patch(f"{reconcile_module}.maybe_reconcile_dag"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {"sync_frequency": "24hour"},
            )

        self.assertEqual(response.status_code, 400, response.json())
        self.assertIn("not wired into the data modeling DAG", str(response.json()))

    def test_update_sync_frequency_rolls_back_invalid_target(self):
        from products.data_modeling.backend.facade.api import UnsatisfiableFrequencyError, get_declared_target

        saved_query = self._create_saved_query_for_frequency_tests()
        reconcile_module = "products.data_modeling.backend.logic.schedule_reconcile"

        with (
            patch(
                f"{reconcile_module}.apply_saved_query_frequency_target",
                side_effect=UnsatisfiableFrequencyError("target is fresher than its sources deliver"),
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {"sync_frequency": "15min"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertIsNone(get_declared_target(Node.objects.get(saved_query_id=saved_query["id"])))

    def _read_sync_frequency(self, saved_query_id: str, action: str) -> str | None:
        if action == "retrieve":
            response = self.client.get(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}",
            )
            self.assertEqual(response.status_code, 200, response.json())
            return response.json()["sync_frequency"]

        response = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/")
        self.assertEqual(response.status_code, 200, response.json())
        row = next(result for result in response.json()["results"] if result["id"] == saved_query_id)
        return row["sync_frequency"]

    @parameterized.expand(
        [
            ("retrieve_tiered", "retrieve", timedelta(hours=6), None, "6hour"),
            ("list_tiered", "list", timedelta(hours=6), None, "6hour"),
            ("retrieve_ignores_interval_column", "retrieve", None, timedelta(hours=24), None),
            ("list_ignores_interval_column", "list", None, timedelta(hours=24), None),
            ("retrieve_unscheduled", "retrieve", None, None, None),
            ("list_unscheduled", "list", None, None, None),
        ]
    )
    def test_sync_frequency_read_comes_from_the_node_target(
        self,
        _name: str,
        action: str,
        node_target: timedelta | None,
        interval: timedelta | None,
        expected: str | None,
    ):
        # The list and retrieve actions use different serializer classes: cover both.
        from products.data_modeling.backend.facade.api import set_declared_target

        saved_query = self._create_saved_query_for_frequency_tests()
        if node_target is not None:
            set_declared_target(Node.objects.get(saved_query_id=saved_query["id"]), node_target)
        DataWarehouseSavedQuery.objects.filter(id=saved_query["id"]).update(sync_frequency_interval=interval)

        self.assertEqual(self._read_sync_frequency(saved_query["id"], action), expected)

    def test_sync_frequency_read_hits_the_node_table_once_per_page(self):
        # N+1 guard: view-list serializes a whole page, so a per-view target lookup would issue
        # one node query per view.
        from products.data_modeling.backend.facade.api import set_declared_target

        for name in ("view_a", "view_b", "view_c"):
            saved_query = self._create_saved_query_for_frequency_tests(name=name)
            set_declared_target(Node.objects.get(saved_query_id=saved_query["id"]), timedelta(hours=6))

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/")

        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual([row["sync_frequency"] for row in response.json()["results"]], ["6hour"] * 3)
        node_queries = [q for q in queries.captured_queries if Node._meta.db_table in q["sql"]]
        self.assertEqual(len(node_queries), 1, node_queries)

    def test_sync_frequency_is_a_writable_field(self):
        # Regression: sync_frequency used to be a read-only SerializerMethodField, so it was
        # marked readOnly in the generated OpenAPI/MCP schemas and silently dropped from writes.
        from products.data_warehouse.backend.presentation.views.saved_query.editing import (
            DataWarehouseSavedQuerySerializer,
        )

        field = DataWarehouseSavedQuerySerializer().fields["sync_frequency"]
        self.assertFalse(field.read_only)

    def _create_view_with_a_consumer(self, consumer_target: timedelta) -> dict:
        """An upstream view whose only downstream consumer declares `consumer_target`.

        A consumer ceiling is the cheapest real bound to build here: it needs one extra saved
        query, where a source floor would need a warehouse table plus a schema to hang an
        interval off. The bound arithmetic itself is covered in test_freshness.
        """
        from products.data_modeling.backend.facade.api import set_declared_target

        upstream = self._create_saved_query_for_frequency_tests(name="upstream_view")
        consumer = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {"name": "consumer_view", "query": {"kind": "HogQLQuery", "query": "select event from upstream_view"}},
        )
        self.assertEqual(consumer.status_code, 201, consumer.json())
        set_declared_target(Node.objects.get(saved_query_id=consumer.json()["id"]), consumer_target)
        return upstream

    def _read_frequency_bounds(self, saved_query_id: str) -> dict:
        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}",
        )
        self.assertEqual(response.status_code, 200, response.json())
        return response.json()["sync_frequency_bounds"]

    def test_bounds_offer_the_per_view_cadence_options(self):
        # The picker renders from this payload. Serving no options hides a control that works.
        saved_query = self._create_saved_query_for_frequency_tests()

        bounds = self._read_frequency_bounds(saved_query["id"])

        self.assertEqual(bounds["frequency_mode"], "tiered")
        self.assertTrue(bounds["options"])

    def _six_hour_plan_floor(self, flag_enabled: bool) -> Any:
        self.organization.available_product_features = [
            {"key": AvailableFeature.DATA_MODELING_REFRESH_INTERVAL, "name": "Refresh interval", "limit": 360}
        ]
        self.organization.save(update_fields=["available_product_features"])
        return patch(
            "products.data_modeling.backend.logic.refresh_floor.feature_enabled_or_false", return_value=flag_enabled
        )

    @parameterized.expand(
        [
            ("consumer_ceiling", timedelta(hours=6), False, "consumer"),
            ("plan_floor", timedelta(days=30), True, "plan"),
        ]
    )
    def test_every_offered_cadence_is_accepted_and_every_withheld_one_is_refused(
        self, _name, consumer_target, plan_floor, blocked_by
    ):
        # The whole point of serving bounds is that the picker and the write path cannot
        # disagree. Walk every option the API offered and hold the PATCH to that promise.
        upstream = self._create_view_with_a_consumer(consumer_target=consumer_target)
        with self._six_hour_plan_floor(plan_floor):
            options = self._read_frequency_bounds(upstream["id"])["options"]
            self.assertTrue(any(option["allowed"] for option in options))
            self.assertIn(blocked_by, {option["blocked_by"] for option in options if not option["allowed"]})

            for option in options:
                with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
                    response = self.client.patch(
                        f"/api/environments/{self.team.id}/warehouse_saved_queries/{upstream['id']}",
                        {"sync_frequency": option["cadence"]},
                    )
                self.assertEqual(response.status_code, 200 if option["allowed"] else 400, (option, response.json()))

    @parameterized.expand([("floored", True, "6 hours"), ("not_floored", False, None)])
    def test_bounds_report_the_plan_floor_and_keep_a_faster_saved_cadence(self, _name, plan_floor, expected_label):
        from products.data_modeling.backend.facade.api import set_declared_target

        saved_query = self._create_saved_query_for_frequency_tests()
        set_declared_target(Node.objects.get(saved_query_id=saved_query["id"]), timedelta(minutes=15))

        with self._six_hour_plan_floor(plan_floor):
            response = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}")

        self.assertEqual(response.status_code, 200, response.json())
        bounds = response.json()["sync_frequency_bounds"]
        self.assertEqual(response.json()["sync_frequency"], "15min")
        self.assertEqual(
            bounds["plan_floor"],
            {"label": expected_label, "blocker": None, "pinned": False} if expected_label else None,
        )

    def test_retrieve_reports_a_plan_floor_rewrite(self):
        from products.data_modeling.backend.facade.api import clamp_dag_targets_to_plan_floor, set_declared_target

        saved_query = self._create_saved_query_for_frequency_tests()
        node = Node.objects.get(saved_query_id=saved_query["id"])
        set_declared_target(node, timedelta(minutes=15))

        with (
            self._six_hour_plan_floor(True),
            patch("products.data_modeling.backend.logic.schedule_reconcile.reconcile_dag_schedules"),
            patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"),
            patch("products.data_modeling.backend.logic.schedule_reconcile.ph_background_capture"),
        ):
            self.assertEqual(clamp_dag_targets_to_plan_floor(self.team.pk, str(node.dag_id)), 1)
            response = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}")

        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(response.json()["sync_frequency"], "6hour")
        plan_clamp = response.json()["plan_clamp"]
        self.assertEqual(
            (plan_clamp["previous_target_seconds"], plan_clamp["plan_floor_seconds"]), (900, 21600), plan_clamp
        )

    def test_a_withheld_cadence_names_the_view_that_withholds_it(self):
        # A disabled option with no reason reads as a broken control. Every block carries the
        # node someone would have to change, by name, not just an id.
        upstream = self._create_view_with_a_consumer(consumer_target=timedelta(hours=6))

        bounds = self._read_frequency_bounds(upstream["id"])

        blocked = {option["cadence"]: option for option in bounds["options"] if not option["allowed"]}
        self.assertEqual(sorted(blocked), ["12hour", "24hour", "30day", "7day"])
        self.assertEqual(blocked["24hour"]["blocked_by"], "consumer")
        self.assertEqual(blocked["24hour"]["blocker"]["name"], "consumer_view")
        self.assertEqual(
            bounds["ceiling"], {"label": "6 hours", "blocker": blocked["24hour"]["blocker"], "pinned": False}
        )
        self.assertIsNone(bounds["floor"])

    def test_the_refusal_names_the_same_view_the_bounds_blamed(self):
        # Bounds and refusals are two views of one rule, so a caller that ignores the bounds and
        # writes anyway must be told the same thing the picker would have shown.
        upstream = self._create_view_with_a_consumer(consumer_target=timedelta(hours=6))

        with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{upstream['id']}",
                {"sync_frequency": "24hour"},
            )

        self.assertEqual(response.status_code, 400, response.json())
        self.assertIn("consumer_view", str(response.json()))

    @parameterized.expand(
        [
            ("materialized_with_a_slower_target", NodeType.MAT_VIEW, timedelta(days=1), ["upstream_view"]),
            # with no target it would not run at all until this view drags it along
            ("materialized_without_a_target", NodeType.MAT_VIEW, None, ["upstream_view"]),
            # an ephemeral view never runs, so nothing about it speeds up
            ("ephemeral", NodeType.VIEW, timedelta(days=1), []),
            # a pinned view keeps its own cadence whatever its consumers ask for
            ("pinned", NodeType.MAT_VIEW, timedelta(days=1), [], True),
        ]
    )
    def test_an_option_names_the_upstream_views_it_speeds_up(
        self, _name, upstream_type, upstream_target, expected, upstream_pinned=False
    ):
        # A finer cadence downstream drags slower upstream views along with it. The picker has to
        # say so before the write, or the upstream cadences change behind the user's back.
        from products.data_modeling.backend.facade.api import apply_saved_query_frequency_target, set_declared_target

        upstream = self._create_view_with_a_consumer(consumer_target=timedelta(days=1))
        upstream_node = Node.objects.get(saved_query_id=upstream["id"])
        upstream_node.type = upstream_type
        upstream_node.save(update_fields=["type"])
        if upstream_target is not None:
            set_declared_target(upstream_node, upstream_target)
        if upstream_pinned:
            apply_saved_query_frequency_target(
                DataWarehouseSavedQuery.objects.get(id=upstream["id"]), None, pinned=True, keep_target=True
            )
        consumer_id = DataWarehouseSavedQuery.objects.get(team=self.team, name="consumer_view").id

        options = {option["cadence"]: option for option in self._read_frequency_bounds(str(consumer_id))["options"]}

        self.assertEqual([view["name"] for view in options["6hour"]["speeds_up"]], expected)
        self.assertFalse(options["6hour"]["speeds_up_withheld"])
        self.assertEqual(options["24hour"]["speeds_up"], [])

    def test_bounds_stay_off_the_list_page(self):
        # Bounds cost a graph walk per view, so serving them on a page of views is an N+1. The
        # picker only ever renders on one view's panel, so retrieve is the only place they belong.
        from products.data_warehouse.backend.presentation.views.saved_query.view_state import (
            DataWarehouseSavedQueryMinimalSerializer,
        )

        self.assertNotIn("sync_frequency_bounds", DataWarehouseSavedQueryMinimalSerializer().fields)

    def _create_saved_query(self) -> dict:
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201)
        return response.json()

    def test_create_applies_the_requested_sync_frequency(self) -> None:
        from products.data_modeling.backend.facade.api import get_declared_target

        with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/",
                {
                    "name": "event_view",
                    "query": {"kind": "HogQLQuery", "query": "select event from events LIMIT 100"},
                    "sync_frequency": "6hour",
                },
            )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["sync_frequency"], "6hour")
        self.assertEqual(
            get_declared_target(Node.objects.get(saved_query_id=response.json()["id"])), timedelta(hours=6)
        )

    def test_explicit_null_sync_frequency_clears_the_target(self) -> None:
        from products.data_modeling.backend.facade.api import get_declared_target

        saved_query = self._create_saved_query_for_frequency_tests()
        url = f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}"
        with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
            initial = self.client.patch(url, {"sync_frequency": "6hour"})
            self.assertEqual(initial.status_code, 200, initial.content)
            response = self.client.patch(url, {"sync_frequency": None})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(response.json()["sync_frequency"])
        self.assertIsNone(get_declared_target(Node.objects.get(saved_query_id=saved_query["id"])))

    @parameterized.expand([("never", "never"), ("null", None)])
    def test_pausing_a_connection_view_clears_the_target_it_already_had(self, _name: str, value: str | None) -> None:
        from products.data_modeling.backend.facade.api import get_declared_target, set_declared_target

        saved_query = self._create_saved_query_for_frequency_tests()
        node = Node.objects.get(saved_query_id=saved_query["id"])
        set_declared_target(node, timedelta(hours=12))
        view = DataWarehouseSavedQuery.objects.get(id=saved_query["id"])
        assert view.query is not None
        DataWarehouseSavedQuery.objects.filter(id=view.id).update(
            query={**view.query, "connectionId": str(uuid.uuid4())}
        )

        with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {"sync_frequency": value},
                format="json",
            )

        self.assertEqual(response.status_code, 200, response.content)
        node.refresh_from_db()
        self.assertIsNone(get_declared_target(node))

    @parameterized.expand(
        [("unknown", "every_fortnight"), ("list", []), ("dict", {}), ("number", 5), ("boolean", True)]
    )
    def test_update_sync_frequency_rejects_invalid_value(self, _name, value):
        saved_query = self._create_saved_query()

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
            {"sync_frequency": value},
        )
        self.assertEqual(response.status_code, 400, response.content)

    def test_update_with_types(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201)
        saved_query = response.json()

        with patch.object(DataWarehouseSavedQuery, "get_columns") as mock_get_columns:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {
                    "name": "event_view",
                    "query": {
                        "kind": "HogQLQuery",
                        "query": "select event as event from events LIMIT 100",
                    },
                    "types": [["event", "Nullable(String)"]],
                },
            )

            mock_get_columns.assert_not_called()

    def test_saved_query_doesnt_exist(self):
        saved_query_1_response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from event_view LIMIT 100",
                },
            },
        )
        self.assertEqual(saved_query_1_response.status_code, 400, saved_query_1_response.content)

    @parameterized.expand([("same_name", "event_view"), ("renamed", "event_view_renamed")])
    def test_view_updated(self, _name, new_name):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query_1_response = response.json()
        initial_updated_at = saved_query_1_response["updated_at"]
        saved_query_1_response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/" + saved_query_1_response["id"],
            {
                "name": new_name,
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select distinct_id as distinct_id from events LIMIT 100",
                },
                "edited_history_id": saved_query_1_response["latest_history_id"],
            },
        )

        self.assertEqual(saved_query_1_response.status_code, 200, saved_query_1_response.content)
        view_1 = saved_query_1_response.json()
        self.assertEqual(view_1["name"], new_name)
        self.assertGreater(view_1["updated_at"], initial_updated_at)
        self.assertEqual(
            view_1["columns"],
            [
                {
                    "key": "distinct_id",
                    "name": "distinct_id",
                    "type": "string",
                    "schema_valid": True,
                    "fields": None,
                    "table": None,
                    "chain": None,
                    "description": None,
                }
            ],
        )

    def test_query_edit_builds_one_database_for_the_caller_and_one_for_lineage(self) -> None:
        created = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {"name": "event_view", "query": {"kind": "HogQLQuery", "query": "select event as event from events"}},
        ).json()
        triggers = ("saved_query_save", "saved_query_dag_sync", "printer", "direct")
        builds_before = {trigger: _hogql_database_builds(trigger) for trigger in triggers}

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{created['id']}",
            {
                "query": {"kind": "HogQLQuery", "query": "select distinct_id as distinct_id from events"},
                "edited_history_id": created["latest_history_id"],
            },
        )

        self.assertEqual(response.status_code, 200, response.content)
        builds = {trigger: _hogql_database_builds(trigger) - builds_before[trigger] for trigger in triggers}
        self.assertEqual(builds, {"saved_query_save": 1, "saved_query_dag_sync": 1, "printer": 0, "direct": 0})

    def test_nested_view(self):
        saved_query_1_response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(saved_query_1_response.status_code, 201, saved_query_1_response.content)

        saved_view_2_response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "outer_event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event from event_view LIMIT 100",
                },
            },
        )
        self.assertEqual(saved_view_2_response.status_code, 201, saved_view_2_response.content)

    def test_ancestors(self):
        query = """\
          select
            e.event as event,
            p.properties as properties
          from events as e
          left join persons as p on e.person_id = p.id
          where e.event = 'login'
        """

        response_parent = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": query,
                },
            },
        )

        response_child = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view_2",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from event_view",
                },
            },
        )

        self.assertEqual(response_parent.status_code, 201, response_parent.content)
        self.assertEqual(response_child.status_code, 201, response_child.content)

        saved_query_parent_id = response_parent.json()["id"]
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_parent_id}/ancestors",
        )

        self.assertEqual(response.status_code, 200, response.content)
        parent_ancestors = response.json()["ancestors"]
        parent_ancestors.sort()
        self.assertEqual(parent_ancestors, ["events", "persons"])

        saved_query_child_id = response_child.json()["id"]
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_child_id}/ancestors",
        )

        self.assertEqual(response.status_code, 200, response.content)
        child_ancestors = response.json()["ancestors"]
        child_ancestors.sort()
        self.assertEqual(child_ancestors, sorted([saved_query_parent_id, "events", "persons"]))

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_child_id}/ancestors", {"level": 1}
        )

        self.assertEqual(response.status_code, 200, response.content)
        child_ancestors_level_1 = response.json()["ancestors"]
        child_ancestors_level_1.sort()
        self.assertEqual(child_ancestors_level_1, [saved_query_parent_id])

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_child_id}/ancestors", {"level": 2}
        )
        self.assertEqual(response.status_code, 200, response.content)
        child_ancestors_level_2 = response.json()["ancestors"]
        child_ancestors_level_2.sort()
        self.assertEqual(child_ancestors_level_2, sorted([saved_query_parent_id, "events", "persons"]))

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_child_id}/ancestors", {"level": 10}
        )
        self.assertEqual(response.status_code, 200, response.content)
        child_ancestors_level_10 = response.json()["ancestors"]
        child_ancestors_level_10.sort()
        self.assertEqual(child_ancestors_level_10, sorted([saved_query_parent_id, "events", "persons"]))

    @parameterized.expand(
        [
            ("ancestors", 0),
            ("ancestors", -1),
            ("ancestors", "all"),
            ("ancestors", 1.5),
            ("ancestors", True),
            ("descendants", 0),
            ("descendants", -1),
            ("descendants", "all"),
            ("descendants", 1.5),
            ("descendants", True),
        ]
    )
    def test_lineage_refuses_a_level_it_cannot_walk(self, action, level):
        created = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view_level",
                "query": {"kind": "HogQLQuery", "query": "select event as event from events"},
            },
        )
        self.assertEqual(created.status_code, 201, created.content)

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{created.json()['id']}/{action}",
            {"level": level},
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["attr"], "level", response.content)

    def test_descendants(self):
        query = """\
          select
            e.event as event,
            p.properties as properties
          from events as e
          left join persons as p on e.person_id = p.id
          where e.event = 'login'
        """

        response_parent = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": query,
                },
            },
        )

        response_child = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view_2",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from event_view",
                },
            },
        )

        response_grand_child = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view_3",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from event_view_2",
                },
            },
        )

        self.assertEqual(response_parent.status_code, 201, response_parent.content)
        self.assertEqual(response_child.status_code, 201, response_child.content)
        self.assertEqual(response_grand_child.status_code, 201, response_grand_child.content)

        saved_query_parent_id = response_parent.json()["id"]
        saved_query_child_id = response_child.json()["id"]
        saved_query_grand_child_id = response_grand_child.json()["id"]
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_parent_id}/descendants",
        )

        self.assertEqual(response.status_code, 200, response.content)
        parent_descendants = response.json()["descendants"]
        self.assertEqual(
            sorted(parent_descendants),
            sorted([saved_query_child_id, saved_query_grand_child_id]),
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_parent_id}/descendants",
            {"level": 1},
        )

        self.assertEqual(response.status_code, 200, response.content)
        parent_descendants_level_1 = response.json()["descendants"]
        self.assertEqual(
            parent_descendants_level_1,
            [saved_query_child_id],
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_parent_id}/descendants",
            {"level": 2},
        )

        self.assertEqual(response.status_code, 200, response.content)
        parent_descendants_level_2 = response.json()["descendants"]
        self.assertEqual(
            sorted(parent_descendants_level_2),
            sorted([saved_query_child_id, saved_query_grand_child_id]),
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_child_id}/descendants",
        )

        self.assertEqual(response.status_code, 200, response.content)
        child_ancestors = response.json()["descendants"]
        self.assertEqual(child_ancestors, [saved_query_grand_child_id])

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_grand_child_id}/descendants",
        )

        self.assertEqual(response.status_code, 200, response.content)
        child_ancestors = response.json()["descendants"]
        self.assertEqual(child_ancestors, [])

    def test_ancestors_identify_warehouse_table_nodes_by_id(self):
        dag = DAG.get_or_create_default(self.team)
        consumer = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="consumer_view",
            query={"kind": "HogQLQuery", "query": "select 1"},
            created_by=self.user,
        )
        consumer_node = Node.objects.create(team=self.team, saved_query=consumer, dag=dag, type=NodeType.VIEW)
        warehouse_table = DataWarehouseTable.objects.create(
            team=self.team, name="stripe_charges", format="Parquet", url_pattern="s3://bucket/path"
        )
        warehouse_node = Node.objects.create(
            team=self.team,
            dag=dag,
            name="stripe_charges",
            type=NodeType.TABLE,
            properties={"origin": "warehouse", "warehouse_table_id": str(warehouse_table.id)},
        )
        Edge.objects.create(team=self.team, dag=dag, source=warehouse_node, target=consumer_node)

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{consumer.id}/ancestors",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["ancestors"], [str(warehouse_table.id)])

    def test_descendants_omit_a_metric_that_reads_the_view(self):
        dag = DAG.get_or_create_default(self.team)
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="accounts_view",
            query={"kind": "HogQLQuery", "query": "select 1"},
            created_by=self.user,
        )
        view_node = Node.objects.create(team=self.team, saved_query=view, dag=dag, type=NodeType.VIEW)
        metric_node = Node.objects.create(
            team=self.team,
            dag=dag,
            name="weekly_active_accounts",
            type=NodeType.METRIC,
            metric_id=uuid.uuid4(),
        )
        Edge.objects.create(team=self.team, dag=dag, source=view_node, target=metric_node)

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{view.id}/descendants",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["descendants"], [])

    def test_lineage_unions_the_nodes_of_one_saved_query_across_dags(self):
        # A saved query may hold a node in more than one DAG. Its lineage is the union of what
        # every node reaches; reading one node would silently drop the other DAG's neighbours.
        default_dag = DAG.get_or_create_default(self.team)
        other_dag = DAG.objects.create(team=self.team, name="other")

        def create_view(name: str) -> DataWarehouseSavedQuery:
            return DataWarehouseSavedQuery.objects.create(
                team=self.team, name=name, query={"kind": "HogQLQuery", "query": "select 1"}, created_by=self.user
            )

        shared = create_view("shared_view")
        parent_a, child_a = create_view("parent_a"), create_view("child_a")
        parent_b, child_b = create_view("parent_b"), create_view("child_b")

        def create_node(dag: DAG, query: DataWarehouseSavedQuery) -> Node:
            return Node.objects.create(team=self.team, saved_query=query, dag=dag, type=NodeType.VIEW)

        shared_a, shared_b = create_node(default_dag, shared), create_node(other_dag, shared)
        Edge.objects.create(team=self.team, dag=default_dag, source=create_node(default_dag, parent_a), target=shared_a)
        Edge.objects.create(team=self.team, dag=default_dag, source=shared_a, target=create_node(default_dag, child_a))
        Edge.objects.create(team=self.team, dag=other_dag, source=create_node(other_dag, parent_b), target=shared_b)
        Edge.objects.create(team=self.team, dag=other_dag, source=shared_b, target=create_node(other_dag, child_b))

        base = f"/api/environments/{self.team.id}/warehouse_saved_queries/{shared.id}"

        response = self.client.post(f"{base}/ancestors")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(sorted(response.json()["ancestors"]), sorted([str(parent_a.id), str(parent_b.id)]))

        response = self.client.post(f"{base}/descendants")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(sorted(response.json()["descendants"]), sorted([str(child_a.id), str(child_b.id)]))

        response = self.client.get(f"{base}/dependencies")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"upstream_count": 2, "downstream_count": 2})

    def test_update_without_query_change_doesnt_call_get_columns(self):
        # First create a saved query
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()

        # Now update it without changing the query
        with patch.object(DataWarehouseSavedQuery, "get_columns") as mock_get_columns:
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {"name": "updated_event_view"},  # Only changing the name, not the query
            )

            self.assertEqual(response.status_code, 200, response.content)
            updated_query = response.json()
            self.assertEqual(updated_query["name"], "updated_event_view")

            # Verify get_columns was not called
            mock_get_columns.assert_not_called()

    def test_update_with_query_change_calls_get_columns(self):
        # First create a saved query
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()

        # Now update it with a query change
        with patch.object(DataWarehouseSavedQuery, "get_columns") as mock_get_columns:
            mock_get_columns.return_value = {}
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {
                    "query": {
                        "kind": "HogQLQuery",
                        "query": "select event as event from events LIMIT 10",
                    },
                    "edited_history_id": saved_query["latest_history_id"],
                },
            )

            self.assertEqual(response.status_code, 200, response.content)

            # Verify get_columns was called
            mock_get_columns.assert_called_once()

    @parameterized.expand(
        [
            ("renamed_column", "select 1 as new_id", ["new_id"], True),
            ("unchanged_columns", "select 2 as old_id", ["old_id"], False),
        ]
    )
    def test_update_refreshes_the_columns_of_downstream_views(
        self, _name: str, upstream_sql: str, expected_downstream_columns: list[str], refreshes: bool
    ) -> None:
        upstream = self._create_view("upstream_view", "select 1 as old_id")
        self._create_view("downstream_view", "select * from upstream_view")

        with (
            patch.object(
                refresh_downstream_view_columns, "delay", wraps=refresh_downstream_view_columns.delay
            ) as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{upstream['id']}",
                {
                    "query": {"kind": "HogQLQuery", "query": upstream_sql},
                    "edited_history_id": upstream["latest_history_id"],
                    "acknowledge_breaking_changes": refreshes,
                },
            )

        self.assertEqual(response.status_code, 200, response.content)
        downstream = DataWarehouseSavedQuery.objects.get(team=self.team, name="downstream_view")
        assert downstream.column_order == expected_downstream_columns
        assert delay.called == refreshes

    @parameterized.expand([("editor_exists", False), ("editor_deleted_before_refresh", True)])
    def test_update_skips_downstream_views_the_editor_cannot_read(self, _name: str, delete_editor: bool) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        upstream = self._create_view("upstream_view", "select 1 as old_id")
        downstream = self._create_view("downstream_view", "select old_id from upstream_view")
        editor = self._create_user("editor@example.com")
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=downstream["id"],
            organization_member=OrganizationMembership.objects.get(user=editor, organization=self.organization),
            access_level="none",
        )
        self.client.force_login(editor)

        url = f"/api/environments/{self.team.id}/warehouse_saved_queries/{upstream['id']}"
        body = {
            "query": {"kind": "HogQLQuery", "query": "select 1 as new_id"},
            "edited_history_id": upstream["latest_history_id"],
        }
        refused = self.client.patch(url, body)

        self.assertEqual(refused.status_code, 400, refused.content)
        self.assertEqual(refused.json()["extra"]["affected_views"], [])
        self.assertEqual(refused.json()["extra"]["affected_view_count"], 0)
        self.assertTrue(refused.json()["extra"]["has_hidden_affected_views"])

        with self.captureOnCommitCallbacks() as on_commit_callbacks:
            response = self.client.patch(url, {**body, "acknowledge_breaking_changes": True})
        if delete_editor:
            editor.delete()
        for callback in on_commit_callbacks:
            callback()

        self.assertEqual(response.status_code, 200, response.content)
        assert DataWarehouseSavedQuery.objects.get(pk=downstream["id"]).column_order == ["old_id"]

    @parameterized.expand(
        [
            ("direct", None, "select toString(removed_value) as value from upstream_view"),
            ("exclude_removed", None, "select * exclude (removed_value) from upstream_view"),
            (
                "through_star",
                "select * from upstream_view",
                "select toString(removed_value) as value from passthrough_view",
            ),
        ]
    )
    def test_update_requires_confirmation_when_a_removed_column_breaks_a_downstream_view(
        self, _name: str, passthrough_sql: str | None, downstream_sql: str
    ) -> None:
        upstream = self._create_view("upstream_view", "select 1 as removed_value, 2 as kept_value")
        if passthrough_sql is not None:
            self._create_view("passthrough_view", passthrough_sql)
        self._create_view("downstream_view", downstream_sql)
        url = f"/api/environments/{self.team.id}/warehouse_saved_queries/{upstream['id']}"
        body = {
            "query": {"kind": "HogQLQuery", "query": "select 2 as kept_value"},
            "edited_history_id": upstream["latest_history_id"],
        }

        refused = self.client.patch(url, body, format="json")

        self.assertEqual(refused.status_code, 400, refused.content)
        self.assertEqual(refused.json()["code"], BREAKING_COLUMN_CHANGE_CODE)
        self.assertEqual(refused.json()["extra"]["removed_columns"], ["removed_value"])
        self.assertEqual(refused.json()["extra"]["affected_views"], ["downstream_view"])
        self.assertEqual(refused.json()["extra"]["affected_view_count"], 1)
        self.assertFalse(refused.json()["extra"]["has_hidden_affected_views"])
        self.assertEqual(DataWarehouseSavedQuery.objects.get(pk=upstream["id"]).query, upstream["query"])

        confirmed = self.client.patch(url, {**body, "acknowledge_breaking_changes": True}, format="json")

        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        self.assertEqual(DataWarehouseSavedQuery.objects.get(pk=upstream["id"]).column_order, ["kept_value"])

    @parameterized.expand(
        [
            ("explicit_retained_field", "select kept_value from upstream_view"),
            ("star", "select * from upstream_view"),
            ("star_exclude_retained_field", "select * exclude (excluded_value) from upstream_view"),
        ]
    )
    def test_update_does_not_require_confirmation_when_downstream_views_still_resolve(
        self, _name: str, downstream_sql: str
    ) -> None:
        upstream = self._create_view("upstream_view", "select 1 as removed_value, 2 as kept_value, 3 as excluded_value")
        self._create_view("downstream_view", downstream_sql)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{upstream['id']}",
            {
                "query": {"kind": "HogQLQuery", "query": "select 2 as kept_value, 3 as excluded_value"},
                "edited_history_id": upstream["latest_history_id"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.content)

    def _create_view(self, name: str, sql: str) -> dict[str, Any]:
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {"name": name, "query": {"kind": "HogQLQuery", "query": sql}},
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    @parameterized.expand(
        [
            ("direct", False, False),
            ("through_another_view", True, False),
            ("soft_direct", False, True),
            ("soft_through_another_view", True, True),
        ]
    )
    def test_update_rejects_query_cycle(self, _name: str, use_intermediate_view: bool, soft_update: bool) -> None:
        original_query = "select event as event from events LIMIT 100"
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {"kind": "HogQLQuery", "query": original_query},
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()

        referenced_view = "event_view"
        if use_intermediate_view:
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/",
                {
                    "name": "intermediate_view",
                    "query": {"kind": "HogQLQuery", "query": "select * from event_view"},
                },
            )
            self.assertEqual(response.status_code, 201, response.content)
            referenced_view = "intermediate_view"

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
            {
                "query": {"kind": "HogQLQuery", "query": f"select * from {referenced_view}"},
                "edited_history_id": saved_query["latest_history_id"],
                "soft_update": soft_update,
            },
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["detail"], "Model contains a cycle")
        saved_query_row = DataWarehouseSavedQuery.objects.get(id=saved_query["id"])
        self.assertEqual(saved_query_row.query, {"kind": "HogQLQuery", "query": original_query})

    def test_soft_update_with_query_change_skips_get_columns(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()

        with patch.object(DataWarehouseSavedQuery, "get_columns", side_effect=AssertionError("inference ran")):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {
                    "query": {
                        "kind": "HogQLQuery",
                        "query": "select event as event from events LIMIT 10",
                    },
                    "soft_update": True,
                },
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["query"]["query"], "select event as event from events LIMIT 10")

    def test_update_refuses_saved_query_deleted_during_inference(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()

        def delete_view_during_inference(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]]:
            DataWarehouseSavedQuery.objects.filter(id=saved_query["id"]).update(deleted=True)
            return {}

        with patch.object(DataWarehouseSavedQuery, "get_columns", side_effect=delete_view_during_inference):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {
                    "name": "renamed_event_view",
                    "query": {
                        "kind": "HogQLQuery",
                        "query": "select event as event from events LIMIT 10",
                    },
                    "edited_history_id": saved_query["latest_history_id"],
                },
            )

        self.assertEqual(response.status_code, 404, response.content)
        saved_query_row = DataWarehouseSavedQuery.objects.get(id=saved_query["id"])
        self.assertTrue(saved_query_row.deleted)
        self.assertEqual(saved_query_row.name, "event_view")

    def test_create_with_activity_log(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()
        self.assertEqual(saved_query["name"], "event_view")
        self.assertEqual(saved_query["query"]["kind"], "HogQLQuery")
        self.assertEqual(saved_query["query"]["query"], "select event as event from events LIMIT 100")

        with patch.object(DataWarehouseSavedQuery, "get_columns") as mock_get_columns:
            mock_get_columns.return_value = {}
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {
                    "query": {
                        "kind": "HogQLQuery",
                        "query": "select event as event from events LIMIT 10",
                    },
                    "edited_history_id": saved_query["latest_history_id"],
                },
            )

            self.assertEqual(response.status_code, 200, response.content)

            activity_logs = ActivityLog.objects.filter(
                item_id=saved_query["id"], scope="DataWarehouseSavedQuery"
            ).order_by("-created_at")
            self.assertEqual(activity_logs.count(), 2)
            self.assertEqual(activity_logs[0].activity, "updated")
            latest_detail = cast(dict[str, Any], activity_logs[0].detail)
            query_change = next(change for change in latest_detail["changes"] if change["field"] == "query")
            self.assertEqual(
                query_change["after"],
                {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 10",
                },
            )
            self.assertEqual(
                query_change["before"],
                {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            )
            self.assertEqual(activity_logs[1].activity, "created")
            created_detail = cast(dict[str, Any], activity_logs[1].detail)
            query_change = next(change for change in created_detail["changes"] if change["field"] == "query")
            self.assertEqual(
                query_change["after"],
                {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            )
            self.assertEqual(query_change["before"], None)

            # this should fail because the activity log has changed
            mock_get_columns.reset_mock()
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query['id']}",
                {
                    "query": {
                        "kind": "HogQLQuery",
                        "query": "select event as event from events LIMIT 1",
                    },
                    "edited_history_id": saved_query["latest_history_id"],
                },
            )

            self.assertEqual(response.status_code, 400, response.content)
            self.assertEqual(response.json()["detail"], "The query was modified by someone else.")
            mock_get_columns.assert_not_called()

    def test_revert_materialization(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "event_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        saved_query = response.json()
        saved_query_id = saved_query["id"]

        db_saved_query = DataWarehouseSavedQuery.objects.get(id=saved_query_id)
        db_saved_query.last_run_at = "2025-05-01T00:00:00Z"
        db_saved_query.status = DataWarehouseSavedQuery.Status.COMPLETED
        db_saved_query.is_materialized = True

        mock_table = DataWarehouseTable.objects.create(
            team=self.team, name="event_view", format="Parquet", url_pattern="s3://bucket/path"
        )
        db_saved_query.table = mock_table
        db_saved_query.save()
        Node.objects.filter(saved_query=db_saved_query).update(type=NodeType.MAT_VIEW)
        view_join = DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="event_view",
            source_table_key="event",
            joining_table_name="events",
            joining_table_key="event",
            field_name="events",
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}/revert_materialization",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            list(Node.objects.filter(saved_query=db_saved_query).values_list("type", flat=True)), [NodeType.VIEW]
        )
        self.assertTrue(
            ActivityLog.objects.filter(
                team_id=self.team.id, item_id=saved_query_id, activity="materialization_disabled"
            ).exists()
        )

        db_saved_query.refresh_from_db()
        self.assertIsNone(db_saved_query.last_run_at)
        self.assertIsNone(db_saved_query.latest_error)
        self.assertIsNone(db_saved_query.status)
        self.assertIsNone(db_saved_query.table_id)
        self.assertFalse(db_saved_query.is_materialized)

        # Check the table has been deleted
        mock_table.refresh_from_db()
        self.assertTrue(mock_table.deleted)
        view_join.refresh_from_db()
        self.assertFalse(view_join.deleted)

    def test_create_with_existing_name(self):
        DataWarehouseTable.objects.create(
            team=self.team, name="some_event_table", format="Parquet", url_pattern="s3://bucket/path"
        )
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "some_event_table",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "A table or view with this name already exists. Choose a different name."

    def test_update_saved_query_with_managed_viewset_fails(self):
        """Test that updating a saved query with managed viewset fails with correct error message"""
        managed_viewset = DataWarehouseManagedViewSet.objects.create(
            team=self.team,
            kind=DataWarehouseManagedViewSetKind.REVENUE_ANALYTICS,
        )

        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="managed_view",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            managed_viewset=managed_viewset,
            created_by=self.user,
        )

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}",
                {
                    "name": "updated_managed_view",
                    "query": {
                        "kind": "HogQLQuery",
                        "query": "select event as event from events LIMIT 200",
                    },
                },
            )

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["detail"], "Cannot update a query from a managed viewset")

    @parameterized.expand(
        [
            (
                "endpoint",
                DataWarehouseSavedQuery.Origin.ENDPOINT,
                400,
                "The models namespace is reserved for data models. Choose a different name.",
            ),
            ("authored", DataWarehouseSavedQuery.Origin.DATA_WAREHOUSE, 200, None),
        ]
    )
    def test_rename_into_models_namespace(
        self, _case: str, origin: str, expected_status: int, expected_detail: str | None
    ) -> None:
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="revenue",
            origin=origin,
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}",
            {"name": "models.revenue"},
        )

        self.assertEqual(response.status_code, expected_status, response.content)
        self.assertEqual(response.json().get("detail"), expected_detail)

    def _model_with_a_dependent(self) -> tuple[DataWarehouseSavedQuery, DataWarehouseSavedQuery]:
        renamed = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="stg_signups",
            query={"kind": "HogQLQuery", "query": "select 1 as id"},
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}},
        )
        dependent = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="signups_report",
            query={"kind": "HogQLQuery", "query": "select stg_signups.id -- keep me\nfrom stg_signups"},
            incremental_config={"enabled": True, "incremental_key": "id", "unique_key": ["id"]},
            status=DataWarehouseSavedQuery.Status.COMPLETED,
        )
        fingerprint = definition_fingerprint(dependent.query, get_incremental_config(dependent))
        engine_state = {
            "watermark": "2026-01-01T00:00:00+00:00",
            "watermark_type": "datetime",
            "definition_fingerprint": fingerprint,
        }
        dependent.incremental_state = {**engine_state, TRINO_INCREMENTAL_SCOPE: engine_state}
        dependent.save()
        return renamed, dependent

    def _patch_rename_reporting(self) -> mock.Mock:
        return self.enterContext(
            patch("products.data_warehouse.backend.presentation.views.saved_query.viewset.report_user_action")
        )

    def _rename_outcomes(self, report_user_action: mock.Mock) -> list[tuple[str, str]]:
        outcomes = []
        for call in report_user_action.call_args_list:
            event, properties = call.args[1:3]
            assert event == "view rename requested"
            # Model names and SQL are customer-authored, so only these keys may leave.
            assert set(properties) <= {
                "saved_query_id",
                "stage",
                "outcome",
                "duration_ms",
                "dependents_count",
                "blocked_count",
                "joins_count",
            }, properties
            outcomes.append((properties["stage"], properties["outcome"]))
        return outcomes

    def test_rename_rewrites_the_models_that_read_it(self) -> None:
        renamed, dependent = self._model_with_a_dependent()
        join = DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="stg_signups",
            source_table_key="id",
            joining_table_name="events",
            joining_table_key="distinct_id",
            field_name="events",
        )
        url = f"/api/environments/{self.team.id}/warehouse_saved_queries/{renamed.id}"
        after = "select staging.signups.id -- keep me\nfrom staging.signups"
        report_rename = self._patch_rename_reporting()

        with patch.object(Database, "create_for", wraps=Database.create_for) as create_for:
            plan = self.client.post(f"{url}/rename_plan/", {"name": "staging.signups"})
        assert create_for.call_count == 2

        assert plan.status_code == 200, plan.content
        assert plan.json() == {
            "name": "staging.signups",
            "dependents": [
                {
                    "id": str(dependent.id),
                    "name": "signups_report",
                    "before": cast(dict[str, Any], dependent.query)["query"],
                    "after": after,
                }
            ],
            "blocked": [],
            "joins": [
                {
                    "id": str(join.id),
                    "field_name": "events",
                    "source_table_name_before": "stg_signups",
                    "source_table_name_after": "staging.signups",
                    "joining_table_name_before": "events",
                    "joining_table_name_after": "events",
                }
            ],
            "plan_token": plan.json()["plan_token"],
        }
        assert DataWarehouseSavedQuery.objects.get(id=dependent.id).query == dependent.query
        assert DataWarehouseJoin.objects.get(id=join.id).source_table_name == "stg_signups"

        renamed_at = timezone.now() + timedelta(hours=1)
        with (
            patch.object(Database, "create_for", wraps=Database.create_for) as create_for,
            patch(
                "products.data_warehouse.backend.presentation.views.saved_query.editing.report_user_action"
            ) as report_user_action,
            time_machine.travel(renamed_at, tick=False),
        ):
            response = self.client.post(
                f"{url}/rename/",
                {"name": "staging.signups", "plan_token": plan.json()["plan_token"]},
                headers={"x-posthog-intent": "Renaming the signups staging view"},
            )
        # Once before the locks, once under them, once for the response.
        assert create_for.call_count == 3

        assert response.status_code == 200, response.content
        assert response.json()["name"] == "staging.signups"
        report_user_action.assert_called_once()
        event, properties = report_user_action.call_args.args[1:3]
        assert (event, properties["saved_query_id"], properties["name_changed"], properties["query_changed"]) == (
            "view updated",
            str(renamed.id),
            True,
            False,
        )
        assert self._rename_outcomes(report_rename) == [("plan", "ok"), ("apply", "ok")]
        counts = {"dependents_count": 1, "blocked_count": 0, "joins_count": 1}
        assert [call.args[2] for call in report_rename.call_args_list] == [
            {"saved_query_id": str(renamed.id), "stage": stage, "outcome": "ok", "duration_ms": mock.ANY, **counts}
            for stage in ("plan", "apply")
        ]
        assert DataWarehouseJoin.objects.get(id=join.id).source_table_name == "staging.signups"
        rename_activity = ActivityLog.objects.get(item_id=str(renamed.id), activity="updated")
        assert cast(dict[str, Any], rename_activity.detail)["changes"][0]["before"] == "stg_signups"
        assert cast(dict[str, Any], rename_activity.detail)["changes"][0]["after"] == "staging.signups"
        rewrite_activity = ActivityLog.objects.get(item_id=str(dependent.id), activity="updated")
        assert rewrite_activity.user == self.user
        assert rewrite_activity.was_impersonated is False
        assert [
            (change["field"], change["before"], change["after"])
            for change in cast(dict[str, Any], rewrite_activity.detail)["changes"]
        ] == [("query", dependent.query, {"kind": "HogQLQuery", "query": after})]
        assert cast(dict[str, Any], rewrite_activity.detail)["context"] == {
            "renamed_model_id": str(renamed.id),
            "old_name": "stg_signups",
            "new_name": "staging.signups",
        }
        assert cast(dict[str, Any], rewrite_activity.detail)["trigger"] == {
            "job_type": "agent",
            "job_id": "",
            "payload": {"intent": "Renaming the signups staging view"},
        }
        stored = DataWarehouseSavedQuery.objects.get(id=dependent.id)
        assert stored.query == {"kind": "HogQLQuery", "query": after}
        assert stored.query_revision != dependent.query_revision
        assert stored.updated_at == renamed_at
        assert stored.query_updated_at == dependent.query_updated_at
        assert stored.status == DataWarehouseSavedQuery.Status.COMPLETED
        for scope in (None, TRINO_INCREMENTAL_SCOPE):
            assert resolve_write_plan(self.team.id, dependent.id, scope=scope).reason == "incremental"

    @parameterized.expand(
        [
            ("blocked_dependent", 400, None, [("plan", "blocked"), ("apply", "blocked")]),
            ("stale_plan_token", 409, None, [("plan", "ok"), ("apply", "stale")]),
            (
                "became_a_managed_view",
                400,
                "Cannot update a query from a managed viewset",
                [("plan", "ok"), ("plan", "refused"), ("apply", "refused")],
            ),
            (
                "became_an_endpoint_view",
                400,
                "This view belongs to an endpoint, so it cannot be renamed.",
                [("plan", "ok"), ("plan", "refused"), ("apply", "refused")],
            ),
            (
                "too_many_views_to_check",
                400,
                "This rename affects too many views to check at once.",
                [("plan", "ok"), ("plan", "too_large"), ("apply", "too_large")],
            ),
        ]
    )
    def test_a_refused_rename_changes_nothing(
        self, case: str, expected_status: int, refusal: str | None, reported: list[tuple[str, str]]
    ) -> None:
        renamed, dependent = self._model_with_a_dependent()
        url = f"/api/environments/{self.team.id}/warehouse_saved_queries/{renamed.id}"
        report_rename = self._patch_rename_reporting()
        if case == "blocked_dependent":
            broken = DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name="broken",
                query={"kind": "HogQLQuery", "query": "select * from stg_signups where"},
            )
        plan = self.client.post(f"{url}/rename_plan/", {"name": "staging.signups"}).json()
        if case == "blocked_dependent":
            assert plan["blocked"] == [{"id": str(broken.id), "name": "broken", "reason": "Its query does not parse."}]
        elif case == "stale_plan_token":
            dependent.query = {"kind": "HogQLQuery", "query": "select id from stg_signups"}
            dependent.query_revision = uuid.uuid4()
            dependent.save()
        elif case == "too_many_views_to_check":
            # The check of the one dependent expands the model twice, before and after the rename.
            self.enterContext(patch("posthog.hogql.compilation.MAX_VIEW_EXPANSIONS", 1))
            refused_plan = self.client.post(f"{url}/rename_plan/", {"name": "staging.signups"})
            assert refused_plan.status_code == 400, refused_plan.content
        else:
            # Changed after the plan, so only the check on the locked row can catch it.
            DataWarehouseSavedQuery.objects.filter(id=renamed.id).update(
                origin=DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET
                if case == "became_a_managed_view"
                else DataWarehouseSavedQuery.Origin.ENDPOINT
            )
            refused_plan = self.client.post(f"{url}/rename_plan/", {"name": "staging.signups"})
            assert refused_plan.status_code == 400, refused_plan.content

        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(f"{url}/rename/", {"name": "staging.signups", "plan_token": plan["plan_token"]})

        assert response.status_code == expected_status, response.content
        # Refused before any row is locked, so a refused request does not hold up other writers.
        assert not [q["sql"] for q in queries.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
        if refusal is not None:
            assert refused_plan.json()["detail"] == refusal
            assert response.json()["detail"] == refusal
        assert DataWarehouseSavedQuery.objects.get(id=renamed.id).name == "stg_signups"
        assert DataWarehouseSavedQuery.objects.get(id=dependent.id).query == dependent.query
        assert self._rename_outcomes(report_rename) == reported

    @parameterized.expand(
        [
            ("no_dependents", False, False, 200, None),
            ("a_dependent", True, False, 400, None),
            ("only_a_join", False, True, 400, None),
            # The parser drops `\0` from a quoted identifier, so this reads the model without containing its name.
            ("an_escaped_dependent", True, False, 400, r"select id from `stg\0_signups`"),
        ]
    )
    def test_patch_renames_only_a_model_nothing_reads(
        self, _case: str, has_dependent: bool, has_join: bool, expected: int, dependent_query: str | None
    ) -> None:
        renamed, dependent = self._model_with_a_dependent()
        if not has_dependent:
            dependent.delete()
        if dependent_query is not None:
            dependent.query = {"kind": "HogQLQuery", "query": dependent_query}
            dependent.save()
        if has_join:
            DataWarehouseJoin.objects.create(
                team=self.team,
                source_table_name="stg_signups",
                source_table_key="id",
                joining_table_name="events",
                joining_table_key="distinct_id",
                field_name="events",
            )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{renamed.id}", {"name": "staging.signups"}
            )

        assert response.status_code == expected, response.content
        # The check takes no lock on the models that may read this one.
        locks = [q["sql"] for q in queries.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
        assert not [lock for lock in locks if "LIKE" in lock.upper()]
        stored = DataWarehouseSavedQuery.objects.get(id=renamed.id)
        assert stored.name == ("staging.signups" if expected == 200 else "stg_signups")
        if has_dependent:
            assert DataWarehouseSavedQuery.objects.get(id=dependent.id).query == dependent.query

    def test_patch_cannot_restore_a_name_a_concurrent_rename_replaced(self) -> None:
        renamed, dependent = self._model_with_a_dependent()
        get_object = DataWarehouseSavedQueryViewSet.get_object

        def read_then_lose_the_race(viewset: DataWarehouseSavedQueryViewSet) -> DataWarehouseSavedQuery:
            instance = get_object(viewset)
            DataWarehouseSavedQuery.objects.filter(id=renamed.id).update(name="staging.signups")
            DataWarehouseSavedQuery.objects.filter(id=dependent.id).update(
                query={"kind": "HogQLQuery", "query": "select staging.signups.id from staging.signups"}
            )
            return instance

        with patch.object(DataWarehouseSavedQueryViewSet, "get_object", read_then_lose_the_race):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{renamed.id}", {"name": "stg_signups"}
            )

        assert response.status_code == 400, response.content
        assert response.json()["detail"] == "Someone else renamed this view. Reload it and try again."
        assert DataWarehouseSavedQuery.objects.get(id=renamed.id).name == "staging.signups"

    def test_rename_rewrites_only_the_model_when_a_table_holds_the_bare_name(self) -> None:
        renamed = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="revenue",
            query={"kind": "HogQLQuery", "query": "select 1 as id"},
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}},
        )
        DataWarehouseTable.objects.create(
            team=self.team,
            name="revenue",
            format="Parquet",
            url_pattern="https://example.com/data.parquet",
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "schema_valid": True}},
        )
        before = "select revenue.id, models.revenue.id from revenue join models.revenue on 1 = 1"
        dependent = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="consumer", query={"kind": "HogQLQuery", "query": before}
        )
        untouched = [
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name="endpoint_query",
                origin=DataWarehouseSavedQuery.Origin.ENDPOINT,
                query={"kind": "HogQLQuery", "query": "select * from models.revenue"},
            ),
            DataWarehouseSavedQuery.objects.create(
                team=self.create_team_with_organization(organization=self.organization),
                name="consumer",
                query={"kind": "HogQLQuery", "query": "select * from models.revenue"},
            ),
        ]
        url = f"/api/environments/{self.team.id}/warehouse_saved_queries/{renamed.id}"
        token = self.client.post(f"{url}/rename_plan/", {"name": "sales"}).json()["plan_token"]

        response = self.client.post(f"{url}/rename/", {"name": "sales", "plan_token": token})

        assert response.status_code == 200, response.content
        assert cast(dict[str, Any], DataWarehouseSavedQuery.objects.get(id=dependent.id).query)[
            "query"
        ] == before.replace("models.revenue", "models.sales")
        for other in untouched:
            assert DataWarehouseSavedQuery.objects.get(id=other.id).query == other.query

    @parameterized.expand([("none",), ("viewer",)])
    def test_rename_needs_edit_access_to_every_dependent(self, access_level: str) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        renamed, dependent = self._model_with_a_dependent()
        url = f"/api/environments/{self.team.id}/warehouse_saved_queries/{renamed.id}"
        report_rename = self._patch_rename_reporting()
        token = self.client.post(f"{url}/rename_plan/", {"name": "staging.signups"}).json()["plan_token"]
        editor = self._create_user("editor@example.com")
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(dependent.pk),
            organization_member=OrganizationMembership.objects.get(user=editor, organization=self.organization),
            access_level=access_level,
        )
        self.client.force_login(editor)

        plan = self.client.post(f"{url}/rename_plan/", {"name": "staging.signups"})
        with CaptureQueriesContext(connection) as queries:
            rename = self.client.post(f"{url}/rename/", {"name": "staging.signups", "plan_token": token})

        assert plan.status_code == 403, plan.content
        assert "stg_signups.id" not in plan.content.decode()
        assert rename.status_code == 403, rename.content
        assert not [q["sql"] for q in queries.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
        assert DataWarehouseSavedQuery.objects.get(id=renamed.id).name == "stg_signups"
        assert DataWarehouseSavedQuery.objects.get(id=dependent.id).query == dependent.query
        assert self._rename_outcomes(report_rename) == [("plan", "ok"), ("plan", "forbidden"), ("apply", "forbidden")]

    @parameterized.expand(
        [
            (action, case, expected_status, outcome)
            for action in ("rename_plan", "rename")
            for case, expected_status, outcome in (
                ("name_already_in_use", 400, "invalid"),
                ("model_does_not_exist", 404, "not_found"),
                ("viewer_of_the_model", 403, "forbidden"),
            )
        ]
    )
    def test_a_rename_refused_before_the_planner_runs_is_reported(
        self, action: str, case: str, expected_status: int, outcome: str
    ) -> None:
        renamed, _ = self._model_with_a_dependent()
        report_rename = self._patch_rename_reporting()
        saved_query_id = uuid.uuid4() if case == "model_does_not_exist" else renamed.id
        if case == "viewer_of_the_model":
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            viewer = self._create_user("viewer@example.com")
            AccessControl.objects.create(
                team=self.team,
                resource="warehouse_view",
                resource_id=str(renamed.pk),
                organization_member=OrganizationMembership.objects.get(user=viewer, organization=self.organization),
                access_level="viewer",
            )
            self.client.force_login(viewer)
        name = "stg_signups" if case == "name_already_in_use" else "staging.signups"

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}/{action}/",
            {"name": name, "plan_token": "not-a-real-token"},
        )

        assert response.status_code == expected_status, response.content
        stage = "plan" if action == "rename_plan" else "apply"
        assert self._rename_outcomes(report_rename) == [(stage, outcome)]
        assert report_rename.call_args.args[2]["saved_query_id"] == str(saved_query_id)
        assert DataWarehouseSavedQuery.objects.get(id=renamed.id).name == "stg_signups"

    def test_a_rename_is_reported_when_the_referer_header_cannot_be_parsed(self) -> None:
        renamed, _ = self._model_with_a_dependent()

        with (
            patch("posthoganalytics.capture") as capture,
            patch(
                "products.data_warehouse.backend.presentation.views.saved_query.viewset.capture_exception"
            ) as tracked,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{renamed.id}/rename_plan/",
                {"name": "staging.signups"},
                HTTP_REFERER="http://[",
            )

        assert response.status_code == 200, response.content
        # The header comes from the caller, so a bad one is not an error to track.
        tracked.assert_not_called()
        sent = [call.kwargs for call in capture.call_args_list if call.kwargs.get("event") == "view rename requested"]
        assert [(event["properties"]["stage"], event["properties"]["outcome"]) for event in sent] == [("plan", "ok")]

    def test_a_rename_succeeds_when_reporting_it_fails(self) -> None:
        renamed, _ = self._model_with_a_dependent()
        url = f"/api/environments/{self.team.id}/warehouse_saved_queries/{renamed.id}"
        token = self.client.post(f"{url}/rename_plan/", {"name": "staging.signups"}).json()["plan_token"]
        report_rename = self._patch_rename_reporting()
        report_rename.side_effect = Exception("analytics is down")
        tracked = self.enterContext(
            patch("products.data_warehouse.backend.presentation.views.saved_query.viewset.capture_exception")
        )

        response = self.client.post(f"{url}/rename/", {"name": "staging.signups", "plan_token": token})

        assert response.status_code == 200, response.content
        assert DataWarehouseSavedQuery.objects.get(id=renamed.id).name == "staging.signups"
        assert tracked.call_count == 1
        assert report_rename.call_count == 2

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_rename_plan_and_rename_share_one_rate_limit_for_a_session(self, _enabled) -> None:
        cache.clear()
        renamed, dependent = self._model_with_a_dependent()
        url = f"/api/environments/{self.team.id}/warehouse_saved_queries/{renamed.id}"

        with patch.object(ModelRenameBurstRateThrottle, "rate", "2/minute"):
            plan = self.client.post(f"{url}/rename_plan/", {"name": "staging.signups"})
            assert plan.status_code == 200, plan.content
            assert self.client.post(f"{url}/rename_plan/", {"name": "staging.signups"}).status_code == 200
            rename = self.client.post(
                f"{url}/rename/", {"name": "staging.signups", "plan_token": plan.json()["plan_token"]}
            )

        assert rename.status_code == 429, rename.content
        assert DataWarehouseSavedQuery.objects.get(id=renamed.id).name == "stg_signups"
        assert DataWarehouseSavedQuery.objects.get(id=dependent.id).query == dependent.query

    def test_delete_saved_query_with_managed_viewset_fails(self):
        """Test that deleting a saved query with managed viewset fails with correct error message"""
        managed_viewset = DataWarehouseManagedViewSet.objects.create(
            team=self.team,
            kind=DataWarehouseManagedViewSetKind.REVENUE_ANALYTICS,
        )

        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="managed_view",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            managed_viewset=managed_viewset,
            created_by=self.user,
        )

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.delete(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}",
            )

            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                response.json()["detail"],
                "Cannot delete a query from a managed viewset directly. Disable the managed viewset instead.",
            )

    def test_revert_materialization_saved_query_with_managed_viewset_fails(self):
        """Test that reverting materialization of a saved query with managed viewset fails with correct error message"""
        managed_viewset = DataWarehouseManagedViewSet.objects.create(
            team=self.team,
            kind=DataWarehouseManagedViewSetKind.REVENUE_ANALYTICS,
        )

        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="managed_view",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            managed_viewset=managed_viewset,
            created_by=self.user,
        )

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/revert_materialization",
            )

            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                response.json()["detail"], "Cannot revert materialization of a query from a managed viewset."
            )

    def test_dependencies_no_dependencies(self):
        """Test dependencies endpoint returns zero counts for a view with no dependencies"""
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "simple_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201)
        saved_query_id = response.json()["id"]

        # Test dependencies endpoint
        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}/dependencies",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["upstream_count"], 1)  # events
        self.assertEqual(data["downstream_count"], 0)  # No downstream dependencies

    def test_dependencies_with_upstream_and_downstream(self):
        """Test dependencies endpoint correctly counts immediate dependencies"""
        # Create parent view
        response_parent = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "parent_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response_parent.status_code, 201)
        parent_id = response_parent.json()["id"]

        # Create child view that depends on parent
        response_child = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "child_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": f"select event as event from parent_view LIMIT 50",
                },
            },
        )
        self.assertEqual(response_child.status_code, 201)
        child_id = response_child.json()["id"]

        # Create grandchild view that depends on child
        response_grandchild = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "grandchild_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": f"select event as event from child_view LIMIT 25",
                },
            },
        )
        self.assertEqual(response_grandchild.status_code, 201)
        grandchild_id = response_grandchild.json()["id"]

        # Test parent dependencies (should have downstream but no upstream saved queries)
        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{parent_id}/dependencies",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["upstream_count"], 1)  # events table
        self.assertEqual(data["downstream_count"], 1)  # child_view

        # Test child dependencies (should have both upstream and downstream)
        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{child_id}/dependencies",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["upstream_count"], 1)  # parent_view (only immediate parent)
        self.assertEqual(data["downstream_count"], 1)  # grandchild_view

        # Test grandchild dependencies (should have upstream but no downstream)
        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{grandchild_id}/dependencies",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["upstream_count"], 1)  # child_view (only immediate parent)
        self.assertEqual(data["downstream_count"], 0)  # No downstream

    def test_dependencies_reads_immediate_edges_without_loading_the_whole_graph(self):
        # The views page fires this endpoint for every visible row, so depth-1 counts must read
        # the adjacent edges off their foreign-key indexes and never rebuild the team-wide graph.
        response_parent = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "parent_view",
                "query": {"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            },
        )
        self.assertEqual(response_parent.status_code, 201)
        parent_id = response_parent.json()["id"]

        response_child = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "child_view",
                "query": {"kind": "HogQLQuery", "query": "select event as event from parent_view LIMIT 50"},
            },
        )
        self.assertEqual(response_child.status_code, 201)

        with CaptureQueriesContext(connection) as context:
            response = self.client.get(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{parent_id}/dependencies",
            )

        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["upstream_count"], 1)  # events table
        self.assertEqual(data["downstream_count"], 1)  # child_view

        edge_queries = [
            query["sql"] for query in context.captured_queries if "posthog_datamodelingedge" in query["sql"]
        ]
        self.assertTrue(edge_queries)
        for sql in edge_queries:
            self.assertTrue('"source_id" IN' in sql or '"target_id" IN' in sql, sql)

    def test_run_history_no_runs(self):
        """Test run_history endpoint returns empty array for a view with no runs"""
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "view_no_runs",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201)
        saved_query_id = response.json()["id"]

        # Test run_history endpoint
        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}/run_history",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["run_history"], [])

    def test_run_history_with_runs(self):
        """Test run_history endpoint returns correct run history"""
        # Create a materialized view
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "materialized_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201)
        saved_query_id = response.json()["id"]
        saved_query = DataWarehouseSavedQuery.objects.get(id=saved_query_id)

        # Create multiple runs with different statuses
        from django.utils import timezone

        now = timezone.now()

        # Create 7 runs to test the limit of 5
        runs = []
        for i in range(7):
            status = DataModelingJob.Status.COMPLETED if i % 2 == 0 else DataModelingJob.Status.FAILED
            run = DataModelingJob.objects.create(
                team=self.team,
                saved_query=saved_query,
                status=status,
                engine=DataModelingJobEngine.CLICKHOUSE,
                last_run_at=now - timedelta(hours=i),
            )
            runs.append(run)

        DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJob.Status.RUNNING,
            engine=DataModelingJobEngine.MANAGED_WAREHOUSE,
            last_run_at=now + timedelta(hours=1),
        )

        # Test run_history endpoint
        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}/run_history",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        # Should return only the 5 most recent runs
        self.assertEqual(len(data["run_history"]), 5)

        # Verify they are ordered by most recent first
        for i in range(len(data["run_history"])):
            expected_status = DataModelingJob.Status.COMPLETED if i % 2 == 0 else DataModelingJob.Status.FAILED
            self.assertEqual(data["run_history"][i]["status"], expected_status)
            self.assertIsNotNone(data["run_history"][i]["timestamp"])

        # Verify the most recent run is first
        most_recent_run = runs[0]
        self.assertEqual(data["run_history"][0]["status"], most_recent_run.status)

    def test_run_history_mixed_statuses(self):
        """Test run_history endpoint with various run statuses"""
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/",
            {
                "name": "mixed_status_view",
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201)
        saved_query_id = response.json()["id"]
        saved_query = DataWarehouseSavedQuery.objects.get(id=saved_query_id)

        from django.utils import timezone

        now = timezone.now()

        # Create runs with different statuses
        statuses = [
            DataModelingJob.Status.COMPLETED,
            DataModelingJob.Status.FAILED,
            DataModelingJob.Status.RUNNING,
            DataModelingJob.Status.CANCELLED,
        ]

        for i, status in enumerate(statuses):
            DataModelingJob.objects.create(
                team=self.team,
                saved_query=saved_query,
                status=status,
                last_run_at=now - timedelta(hours=i),
            )

        # Test run_history endpoint
        response = self.client.get(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query_id}/run_history",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        self.assertEqual(len(data["run_history"]), 4)

        # Verify all different statuses are present
        returned_statuses = [run["status"] for run in data["run_history"]]
        self.assertIn("Completed", returned_statuses)
        self.assertIn("Failed", returned_statuses)
        self.assertIn("Running", returned_statuses)
        self.assertIn("Cancelled", returned_statuses)

    @parameterized.expand([("retrieve",), ("list",)])
    def test_exposes_earliest_suspension_across_nodes(self, route: str):
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="suspended_view_read",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            created_by=self.user,
        )
        nodes = [
            Node.objects.create(
                team=self.team,
                dag=DAG.objects.create(team=self.team, name=f"read_dag_{i}"),
                saved_query=saved_query,
                type=NodeType.MAT_VIEW,
            )
            for i in range(2)
        ]
        with time_machine.travel("2026-07-01T00:00:00Z", tick=False):
            mark_node_suspended(nodes[0], engine="clickhouse", reason="first failure", job_id="job-1")
        with time_machine.travel("2026-07-02T00:00:00Z", tick=False):
            mark_node_suspended(nodes[1], engine="clickhouse", reason="later failure", job_id="job-2")
        for node in nodes:
            node.save()

        base_url = f"/api/environments/{self.team.id}/warehouse_saved_queries/"
        response = self.client.get(f"{base_url}{saved_query.id}/" if route == "retrieve" else base_url)

        self.assertEqual(response.status_code, 200)
        rows = [response.json()] if route == "retrieve" else response.json()["results"]
        suspended = next(row["suspended"] for row in rows if row["id"] == str(saved_query.id))
        self.assertEqual(list(suspended), ["clickhouse"])
        self.assertEqual(suspended["clickhouse"]["reason"], "first failure")
        self.assertEqual(suspended["clickhouse"]["job_id"], "job-1")

    def test_resume_clears_suspension_for_every_node_of_the_query(self):
        # Key access is the point of this surface: the node-level resume is on an INTERNAL viewset,
        # which no API key can reach.
        api_key = self.create_personal_api_key_with_scopes(["warehouse_view:write"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="suspended_view",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            created_by=self.user,
        )
        # One saved query can back several nodes when it landed in duplicate DAGs.
        nodes = [
            Node.objects.create(
                team=self.team,
                dag=DAG.objects.create(team=self.team, name=f"dag_{i}"),
                saved_query=saved_query,
                type=NodeType.MAT_VIEW,
            )
            for i in range(2)
        ]
        for node in nodes:
            mark_node_suspended(node, engine="clickhouse", reason="boom", job_id=str(uuid.uuid4()))
            node.save()

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/resume/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"resumed": True})
        for node in nodes:
            node.refresh_from_db()
            self.assertEqual(suspension_state(node), {})

    def test_resume_with_an_engine_clears_only_that_engine(self):
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="suspended_on_both",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            created_by=self.user,
        )
        node = Node.objects.create(
            team=self.team,
            dag=DAG.objects.create(team=self.team, name="dag"),
            saved_query=saved_query,
            type=NodeType.MAT_VIEW,
        )
        for engine in ("clickhouse", "managed_warehouse"):
            mark_node_suspended(node, engine=engine, reason="boom", job_id=str(uuid.uuid4()))
        node.save()

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/resume/",
            {"engine": "trino"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"resumed": True})
        node.refresh_from_db()
        self.assertEqual(list(suspension_state(node)), ["clickhouse"])

    def test_resume_schedules_clears_suspension_for_every_listed_query(self):
        saved_queries = [
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=f"bulk_suspended_{i}",
                query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
                created_by=self.user,
            )
            for i in range(2)
        ]
        nodes = []
        for i, saved_query in enumerate(saved_queries):
            node = Node.objects.create(
                team=self.team,
                dag=DAG.objects.create(team=self.team, name=f"bulk_dag_{i}"),
                saved_query=saved_query,
                type=NodeType.MAT_VIEW,
            )
            mark_node_suspended(node, engine="clickhouse", reason="boom", job_id=str(uuid.uuid4()))
            node.save()
            nodes.append(node)

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/resume_schedules/",
            {"view_ids": [str(saved_query.id) for saved_query in saved_queries]},
            format="json",
        )

        self.assertEqual(response.status_code, 202)
        for node in nodes:
            node.refresh_from_db()
            self.assertEqual(suspension_state(node), {})

    def test_resume_schedules_skips_a_deleted_view(self):
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="bulk_deleted",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            created_by=self.user,
            deleted=True,
        )
        node = Node.objects.create(
            team=self.team,
            dag=DAG.objects.create(team=self.team, name="bulk_deleted_dag"),
            saved_query=saved_query,
            type=NodeType.MAT_VIEW,
        )
        mark_node_suspended(node, engine="clickhouse", reason="boom", job_id=str(uuid.uuid4()))
        node.save()

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/resume_schedules/",
            {"view_ids": [str(saved_query.id)]},
            format="json",
        )

        self.assertEqual(response.status_code, 202)
        node.refresh_from_db()
        self.assertNotEqual(suspension_state(node), {})

    def test_resume_schedules_rejects_a_malformed_view_id(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/resume_schedules/",
            {"view_ids": ["not-a-uuid"]},
            format="json",
        )

        self.assertEqual(response.status_code, 400)

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_materialize_and_revert_are_rate_limited(self, _rate_limit_enabled_mock):
        api_key = self.create_personal_api_key_with_scopes(["warehouse_view:write"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="rate_limit_test_view",
            query={"kind": "HogQLQuery", "query": "select event as event from events LIMIT 100"},
            created_by=self.user,
        )

        with patch.object(DataWarehouseSavedQuery, "schedule_materialization"):
            for action in ("materialize", "revert_materialization"):
                # First 5 requests should succeed (rate is 5/hour)
                for i in range(5):
                    response = self.client.post(
                        f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/{action}",
                    )
                    assert response.status_code == 200, f"{action} request {i + 1} returned {response.status_code}"

                # 6th request should be throttled
                response = self.client.post(
                    f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/{action}",
                )
                assert response.status_code == 429, f"{action} should be throttled but got {response.status_code}"

                # Clear the throttle cache so the next action starts fresh
                from django.core.cache import cache

                cache.clear()

    def test_a_query_edit_is_refused_when_the_incremental_settings_changed_after_the_view_was_read(self) -> None:
        stored_config = {"enabled": True, "incremental_key": "day", "unique_key": ["day"], "lookback_seconds": 0}
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="daily_counts",
            query={
                "kind": "HogQLQuery",
                "query": "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day",
            },
            created_by=self.user,
        )
        new_query = {
            "kind": "HogQLQuery",
            "query": "SELECT toStartOfDay(timestamp) AS day, event, count() AS c FROM events GROUP BY day, event",
        }

        def store_config_concurrently(*_args: object, **_kwargs: object) -> dict:
            DataWarehouseSavedQuery.objects.filter(id=view.id).update(incremental_config=stored_config)
            return {"day": {"hogql": "DateTimeDatabaseField", "clickhouse": "DateTime64(6, 'UTC')", "valid": True}}

        with patch.object(DataWarehouseSavedQuery, "get_columns", side_effect=store_config_concurrently):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/warehouse_saved_queries/{view.id}",
                {"query": new_query, "edited_history_id": str(view.query_revision)},
            )

        view.refresh_from_db()
        assert (response.status_code, response.json()["detail"]) == (400, INCREMENTAL_CONFIG_CHANGED_REFUSAL)
        assert view.query != new_query


class TestViewEngineFromQuery(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "clickhouse_hogql",
                {},
                ViewEngine(target=ViewEngineTarget.CLICKHOUSE, dialect=ViewEngineDialect.HOGQL),
                True,
            ),
            (
                "clickhouse_ignores_raw",
                {"sendRawQuery": True},
                ViewEngine(target=ViewEngineTarget.CLICKHOUSE, dialect=ViewEngineDialect.HOGQL),
                True,
            ),
            (
                "trino_hogql",
                {"executionTarget": "managed_trino"},
                ViewEngine(target=ViewEngineTarget.MANAGED_TRINO, dialect=ViewEngineDialect.HOGQL),
                True,
            ),
            (
                "trino_raw",
                {"executionTarget": "managed_trino", "sendRawQuery": True},
                ViewEngine(target=ViewEngineTarget.MANAGED_TRINO, dialect=ViewEngineDialect.RAW),
                False,
            ),
            (
                "trino_string_true",
                {"executionTarget": "managed_trino", "sendRawQuery": "true"},
                ViewEngine(target=ViewEngineTarget.MANAGED_TRINO, dialect=ViewEngineDialect.HOGQL),
                True,
            ),
            (
                "trino_wins_over_connection",
                {"executionTarget": "managed_trino", "sendRawQuery": True, "connectionId": "conn-1"},
                ViewEngine(target=ViewEngineTarget.MANAGED_TRINO, dialect=ViewEngineDialect.RAW),
                False,
            ),
            (
                "connection_hogql",
                {"connectionId": "conn-1"},
                ViewEngine(target=ViewEngineTarget.CONNECTION, dialect=ViewEngineDialect.HOGQL, connection_id="conn-1"),
                False,
            ),
            (
                "connection_raw",
                {"connectionId": "conn-1", "sendRawQuery": True},
                ViewEngine(target=ViewEngineTarget.CONNECTION, dialect=ViewEngineDialect.RAW, connection_id="conn-1"),
                False,
            ),
        ]
    )
    def test_from_query(self, _name: str, keys: dict, expected: ViewEngine, runs_on_posthog: bool) -> None:
        engine = ViewEngine.from_query({"kind": "HogQLQuery", "query": "SELECT 1", **keys})
        self.assertEqual(engine, expected)
        for capability in (engine.can_materialize, engine.has_lineage, engine.referenceable_from_clickhouse):
            self.assertEqual(capability.available, runs_on_posthog)
        self.assertEqual(
            engine.column_source,
            ViewColumnSource.CLICKHOUSE_PROBE if runs_on_posthog else ViewColumnSource.CLIENT_TYPES,
        )

    @parameterized.expand(
        [
            ("hogql", {"connectionId": "conn-1"}, True),
            ("raw", {"connectionId": "conn-1", "sendRawQuery": True}, False),
        ]
    )
    def test_connection_models_flag_opens_hogql_connection_views_only(
        self, _name: str, keys: dict, materializes: bool
    ) -> None:
        engine = replace(
            ViewEngine.from_query({"kind": "HogQLQuery", "query": "SELECT 1", **keys}),
            connection_models_enabled=True,
        )
        self.assertEqual(engine.can_materialize.available, materializes)
        self.assertEqual(engine.has_lineage.available, materializes)
        self.assertFalse(engine.referenceable_from_clickhouse.available)


class TestSavedQueryNameValidation(SimpleTestCase):
    def test_unchanged_legacy_root_name_is_allowed_by_serializer(self) -> None:
        instance = DataWarehouseSavedQuery(name="models", origin=DataWarehouseSavedQuery.Origin.DATA_WAREHOUSE)
        serializer = DataWarehouseSavedQuerySerializer(instance=instance, partial=True)
        assert serializer.to_internal_value({"name": "models"}) == {"name": "models"}

    @parameterized.expand(
        [
            ("authored", "models.revenue", DataWarehouseSavedQuery.Origin.DATA_WAREHOUSE),
            ("legacy", "models.revenue", None),
            ("managed_bare", "revenue", DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET),
            ("managed_prefix", "models_v2", DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET),
        ]
    )
    def test_models_namespace_allows_valid_names(self, _case: str, name: str, origin: str | None) -> None:
        instance = DataWarehouseSavedQuery(name=name, origin=origin)
        instance.clean()
        DataWarehouseSavedQuery._meta.get_field("name").run_validators(name)

    @parameterized.expand([("root", "models"), ("nested", "models.revenue")])
    def test_managed_models_namespace_reservation(self, _case: str, name: str) -> None:
        instance = DataWarehouseSavedQuery(name=name, origin=DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET)
        with self.assertRaises(ValidationError):
            instance.clean()
        with self.assertRaises(ValidationError):
            instance.save()

    def test_models_root_is_not_a_model_name(self) -> None:
        with self.assertRaises(ValidationError):
            DataWarehouseSavedQuery._meta.get_field("name").run_validators("models")

    @parameterized.expand([("namespace", "system"), ("nested_name", "system.accounts")])
    def test_reserves_system_namespace(self, _name: str, saved_query_name: str) -> None:
        name_field = DataWarehouseSavedQuery._meta.get_field("name")

        with self.assertRaises(ValidationError) as error:
            name_field.run_validators(saved_query_name)

        assert error.exception.messages == [
            "The system namespace is reserved for built-in tables. Choose a different view name."
        ]


class TestCaptureUnlessUserError(SimpleTestCase):
    @parameterized.expand(
        [
            ("unknown_identifier", wrap_clickhouse_query_error(ServerException("Unknown identifier", code=47)), False),
            ("exposed_ch_error", wrap_clickhouse_query_error(ServerException("Bad argument", code=43)), False),
            ("exposed_hogql_error", ExposedHogQLError("Unknown table"), False),
            ("internal_ch_error", CHQueryErrorS3Error("S3 failed", code=499), True),
            ("unexpected_error", ValueError("boom"), True),
        ]
    )
    def test_captures_only_errors_the_user_did_not_cause(self, _name: str, error: Exception, captured: bool) -> None:
        with patch(
            "products.data_warehouse.backend.presentation.views.saved_query.editing.capture_exception"
        ) as mock_capture:
            _capture_unless_user_error(error)
        assert mock_capture.called is captured


class TestSavedQueryModelsNamespaceGuard(BaseTest):
    @parameterized.expand(
        [
            ("endpoint_nested", "models.revenue", DataWarehouseSavedQuery.Origin.ENDPOINT),
            ("authored_root", "models", DataWarehouseSavedQuery.Origin.DATA_WAREHOUSE),
        ]
    )
    def test_legacy_query_with_reserved_name_can_be_updated(self, _case: str, name: str, origin: str) -> None:
        [saved_query] = DataWarehouseSavedQuery.objects.bulk_create(
            [DataWarehouseSavedQuery(team=self.team, name=name, origin=origin, query={"kind": "HogQLQuery"})]
        )

        saved_query.latest_error = "Materialization failed"
        saved_query.save(update_fields=["latest_error"])

        saved_query.refresh_from_db()
        assert saved_query.latest_error == "Materialization failed"

    def test_existing_endpoint_query_cannot_be_renamed_into_reserved_namespace(self) -> None:
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="revenue", origin=DataWarehouseSavedQuery.Origin.ENDPOINT
        )

        saved_query.name = "models.revenue"
        with self.assertRaises(ValidationError):
            saved_query.save()


class TestMaterializeRequestBody(SimpleTestCase):
    @parameterized.expand(
        [
            # an omitted frequency keeps the pre-request-body behavior
            ("omitted_defaults_to_daily", {}, "24hour"),
            ("explicit_frequency_passes_through", {"sync_frequency": "1hour"}, "1hour"),
            # the deprecated sub-15min cadences the writable field clamps for legacy callers
            ("deprecated_fast_cadence_clamps_up", {"sync_frequency": "1min"}, "15min"),
        ]
    )
    def test_accepted_frequency(self, _name, payload, expected):
        serializer = SavedQueryMaterializeSerializer(data=payload)

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["sync_frequency"] == expected

    def test_never_is_rejected(self):
        # Materializing is what starts the refreshes, so "no resync" is only reachable afterwards.
        serializer = SavedQueryMaterializeSerializer(data={"sync_frequency": "never"})

        assert not serializer.is_valid()
        assert "sync_frequency" in serializer.errors


class TestSavedQueryRunRequestBody(SimpleTestCase):
    def test_related_run_rejects_full_refresh(self):
        serializer = SavedQueryRunSerializer(data={"direction": "upstream", "full_refresh": True})

        assert not serializer.is_valid()
        assert "full_refresh" in serializer.errors


class TestResumeSchedulesRequestBody(SimpleTestCase):
    @parameterized.expand(
        [
            ("view_ids_omitted", {}),
            ("view_ids_empty", {"view_ids": []}),
            # a malformed id must be rejected before it reaches the id__in filter
            ("view_id_not_a_uuid", {"view_ids": ["not-a-uuid"]}),
            ("body_is_a_list", []),
        ]
    )
    def test_rejected_body(self, _name, payload):
        serializer = SavedQueryResumeSchedulesRequestSerializer(data=payload)

        assert not serializer.is_valid()


def _plan(*, blocked: bool) -> ModelRenamePlan:
    blocked_models = (ModelRenameBlocked(saved_query_id=uuid.uuid4(), name="m", reason="r"),) if blocked else ()
    return ModelRenamePlan(rewrites=(), blocked=blocked_models, joins=(), token="token")


def _converted(domain_error: Exception, api_error: Exception) -> Exception:
    # The way the rename actions turn a domain error into an API error: inside its `except` block.
    try:
        try:
            raise domain_error
        except Exception:
            raise api_error
    except Exception as error:
        return error


class TestRenameOutcome(SimpleTestCase):
    @parameterized.expand(
        [
            ("too_large_before_refused", ModelRenameTooLargeError("big"), "too_large"),
            ("refused", ModelRenameRefusedError("no"), "refused"),
            ("stale", ModelRenamePlanStaleError(), "stale"),
            ("blocked", ModelRenameBlockedError(_plan(blocked=True)), "blocked"),
            ("forbidden", exceptions.PermissionDenied(), "forbidden"),
            # `rename_plan` lets it escape as a 500, so it is not an expected refusal.
            ("model_deleted_during_plan", DataWarehouseSavedQuery.DoesNotExist(), None),
            ("lookup_404", Http404(), "not_found"),
            ("api_not_found", exceptions.NotFound(), "not_found"),
            ("invalid_body", exceptions.ValidationError("bad"), "invalid"),
            ("unparseable_body", exceptions.ParseError(), "invalid"),
            (
                "too_large_as_validation_error",
                _converted(ModelRenameTooLargeError("big"), exceptions.ValidationError()),
                "too_large",
            ),
            (
                "refused_as_validation_error",
                _converted(ModelRenameRefusedError("no"), exceptions.ValidationError()),
                "refused",
            ),
            (
                "blocked_as_validation_error",
                _converted(ModelRenameBlockedError(_plan(blocked=True)), exceptions.ValidationError()),
                "blocked",
            ),
            ("stale_as_conflict", _converted(ModelRenamePlanStaleError(), exceptions.APIException()), "stale"),
            (
                "missing_as_not_found",
                _converted(DataWarehouseSavedQuery.DoesNotExist(), exceptions.NotFound()),
                "not_found",
            ),
            ("unexpected_error", ValueError("boom"), None),
        ]
    )
    def test_error_outcome(self, _name: str, error: Exception, expected: str | None) -> None:
        assert rename_outcome(error, None) == expected

    @parameterized.expand([("no_blocked_models", False, "ok"), ("a_blocked_model", True, "blocked")])
    def test_a_plan_that_lists_blocked_models_is_blocked(self, _name: str, blocked: bool, expected: str) -> None:
        assert rename_outcome(None, _plan(blocked=blocked)) == expected

    def test_the_blocked_error_carries_the_plan_counts(self) -> None:
        report = RenameReport(stage="apply", saved_query_id=None)

        properties = report.properties(ModelRenameBlockedError(_plan(blocked=True)))

        assert properties == {
            "stage": "apply",
            "outcome": "blocked",
            "dependents_count": 0,
            "blocked_count": 1,
            "joins_count": 0,
        }


class TestSavedQueryRun(APIBaseTest):
    def _make_saved_query_with_node(self, name: str) -> tuple[DataWarehouseSavedQuery, DAG, Node]:
        dag = DAG.objects.create(team=self.team, name=f"posthog_{self.team.id}")
        saved_query = DataWarehouseSavedQuery.objects.create(
            name=name,
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
        )
        node = Node.objects.create(
            team=self.team,
            dag=dag,
            saved_query=saved_query,
            type=NodeType.VIEW,
        )
        return saved_query, dag, node

    def _trino_client(
        self, running_workflow_ids: frozenset[str] = frozenset(), describe_fails: bool = False
    ) -> AsyncMock:
        client = AsyncMock()

        def handle_for(workflow_id: str) -> mock.Mock:
            handle = mock.Mock()
            if describe_fails:
                handle.describe = AsyncMock(side_effect=RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b""))
            elif workflow_id in running_workflow_ids:
                handle.describe = AsyncMock(return_value=mock.Mock(status=WorkflowExecutionStatus.RUNNING))
            else:
                handle.describe = AsyncMock(side_effect=RPCError("not found", RPCStatusCode.NOT_FOUND, b""))
            return handle

        client.get_workflow_handle = mock.Mock(side_effect=handle_for)
        return client

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_materializes_node(self, mock_sync_connect):
        saved_query, _dag, node = self._make_saved_query_with_node("v2_view")
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["node_ids"], [str(node.id)])
        mock_client.start_workflow.assert_called_once()
        self.assertEqual(mock_client.start_workflow.call_args[0][0], "data-modeling-materialize-view")

    @parameterized.expand(
        [
            ("completed_run_5_minutes_ago", [(DataModelingJob.Status.COMPLETED, 5)], None, 429),
            ("running_run_5_minutes_ago", [(DataModelingJob.Status.RUNNING, 5)], None, 429),
            ("completed_run_20_minutes_ago", [(DataModelingJob.Status.COMPLETED, 20)], None, 200),
            ("failed_run_5_minutes_ago", [(DataModelingJob.Status.FAILED, 5)], None, 200),
            ("cancelled_run_5_minutes_ago", [(DataModelingJob.Status.CANCELLED, 5)], None, 200),
            ("skipped_run_5_minutes_ago", [(DataModelingJob.Status.SKIPPED, 5)], None, 200),
            (
                "skipped_run_after_a_completed_run",
                [(DataModelingJob.Status.SKIPPED, 5), (DataModelingJob.Status.COMPLETED, 10)],
                None,
                429,
            ),
            (
                "managed_warehouse_run_5_minutes_ago",
                [(DataModelingJob.Status.COMPLETED, 5, DataModelingJobEngine.MANAGED_WAREHOUSE)],
                None,
                200,
            ),
            (
                "failed_run_after_a_completed_run",
                [(DataModelingJob.Status.COMPLETED, 10), (DataModelingJob.Status.FAILED, 5)],
                None,
                200,
            ),
            ("query_edited_after_the_run", [(DataModelingJob.Status.COMPLETED, 5)], 2, 200),
            ("query_edited_while_the_run_ran", [(DataModelingJob.Status.COMPLETED, 10)], 8, 200),
        ]
    )
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_with_an_api_key_is_refused_soon_after_the_last_run(
        self, _name, runs, query_edited_minutes_ago, expected_status, mock_sync_connect
    ):
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(['warehouse_view:write'])}"
        )
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client
        now = timezone.now()
        saved_query, _dag, _node = self._make_saved_query_with_node("floored_view")
        if query_edited_minutes_ago is not None:
            saved_query.query_updated_at = now - timedelta(minutes=query_edited_minutes_ago)
            saved_query.save(update_fields=["query_updated_at"])
        for job_status, started_minutes_ago, *engine in runs:
            job = DataModelingJob.objects.create(
                team=self.team,
                saved_query=saved_query,
                status=job_status,
                engine=engine[0] if engine else DataModelingJobEngine.CLICKHOUSE,
                last_run_at=now,
            )
            DataModelingJob.objects.filter(id=job.id).update(created_at=now - timedelta(minutes=started_minutes_ago))

        with time_machine.travel(now, tick=False):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/",
            )

        self.assertEqual(response.status_code, expected_status, response.content)
        if expected_status == 429:
            self.assertEqual(response.headers["Retry-After"], str((15 - runs[-1][1]) * 60))
            mock_client.start_workflow.assert_not_called()
        else:
            mock_client.start_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("single_view_completed", {}, [DataModelingJob.Status.COMPLETED], 200),
            ("with_direction_completed", {"direction": "upstream"}, [DataModelingJob.Status.COMPLETED], 200),
            ("single_view_running", {}, [DataModelingJob.Status.RUNNING], 409),
            ("full_refresh_running", {"full_refresh": True}, [DataModelingJob.Status.RUNNING], 409),
            ("with_direction_running", {"direction": "upstream"}, [DataModelingJob.Status.RUNNING], 409),
            (
                "with_direction_running_then_skipped",
                {"direction": "upstream"},
                [DataModelingJob.Status.RUNNING, DataModelingJob.Status.SKIPPED],
                409,
            ),
        ]
    )
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_from_a_browser_session_is_refused_only_while_a_run_is_in_progress(
        self, _name, body, job_statuses, expected_status, mock_sync_connect
    ):
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client
        saved_query, _dag, node = self._make_saved_query_with_node("floored_view")
        saved_query.incremental_state = {"watermark": "2026-01-01T00:00:00+00:00"}
        saved_query.save(update_fields=["incremental_state"])
        node.type = NodeType.MAT_VIEW
        node.save(update_fields=["type"])
        for minutes_ago, job_status in zip((5, 3), job_statuses):
            job = DataModelingJob.objects.create(
                team=self.team,
                saved_query=saved_query,
                status=job_status,
                engine=DataModelingJobEngine.CLICKHOUSE,
            )
            DataModelingJob.objects.filter(id=job.id).update(created_at=timezone.now() - timedelta(minutes=minutes_ago))

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/",
            body,
        )

        self.assertEqual(response.status_code, expected_status, response.content)
        self.assertEqual(mock_client.start_workflow.call_count, 1 if expected_status == 200 else 0)
        if expected_status == 409:
            saved_query.refresh_from_db()
            self.assertEqual(saved_query.incremental_state, {"watermark": "2026-01-01T00:00:00+00:00"})

    @parameterized.expand(
        [
            (
                "every_built_view_ran_recently",
                10,
                DataModelingJob.Status.COMPLETED,
                NodeType.MAT_VIEW,
                False,
                429,
                "300",
            ),
            ("other_view_failed_recently", 3, DataModelingJob.Status.FAILED, NodeType.MAT_VIEW, False, 429, "600"),
            (
                "other_view_cancelled_recently",
                3,
                DataModelingJob.Status.CANCELLED,
                NodeType.MAT_VIEW,
                False,
                429,
                "600",
            ),
            ("other_view_skipped_recently", 3, DataModelingJob.Status.SKIPPED, NodeType.MAT_VIEW, False, 429, "600"),
            (
                "one_built_view_ran_before_the_limit",
                20,
                DataModelingJob.Status.COMPLETED,
                NodeType.MAT_VIEW,
                False,
                200,
                None,
            ),
            ("one_built_view_never_ran", None, None, NodeType.MAT_VIEW, False, 200, None),
            ("plain_view_never_ran", None, None, NodeType.VIEW, False, 429, "600"),
            ("deleted_view_never_ran", None, None, NodeType.MAT_VIEW, True, 429, "600"),
        ]
    )
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_with_direction_and_an_api_key_is_refused_only_when_every_built_view_ran_recently(
        self,
        _name,
        related_started_minutes_ago,
        related_status,
        related_type,
        related_deleted,
        expected_status,
        expected_retry_after,
        mock_sync_connect,
    ):
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(['warehouse_view:write'])}"
        )
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client
        now = timezone.now()
        saved_query, dag, node = self._make_saved_query_with_node("floored_view")
        node.type = NodeType.MAT_VIEW
        mark_node_suspended(node, engine="clickhouse", reason="boom", job_id="job-1")
        node.save()
        related_saved_query = DataWarehouseSavedQuery.objects.create(
            name="floored_related",
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
            deleted=related_deleted,
        )
        related_node = Node.objects.create(team=self.team, dag=dag, saved_query=related_saved_query, type=related_type)
        Edge.objects.create(team=self.team, dag=dag, source=related_node, target=node)
        runs = [(saved_query, 5, DataModelingJob.Status.COMPLETED)]
        if related_started_minutes_ago is not None:
            runs.append((related_saved_query, related_started_minutes_ago, related_status))
        for run_saved_query, started_minutes_ago, run_status in runs:
            job = DataModelingJob.objects.create(
                team=self.team,
                saved_query=run_saved_query,
                status=run_status,
                engine=DataModelingJobEngine.CLICKHOUSE,
            )
            DataModelingJob.objects.filter(id=job.id).update(created_at=now - timedelta(minutes=started_minutes_ago))

        with time_machine.travel(now, tick=False):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/",
                {"direction": "upstream"},
            )

        self.assertEqual(response.status_code, expected_status, response.content)
        node.refresh_from_db()
        if expected_status == 429:
            self.assertEqual(response.headers["Retry-After"], expected_retry_after)
            mock_client.start_workflow.assert_not_called()
            self.assertIn("clickhouse", suspension_state(node))
        else:
            mock_client.start_workflow.assert_called_once()
            self.assertNotIn("clickhouse", suspension_state(node))

    @parameterized.expand([("upstream",), ("downstream",)])
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_with_dependencies(self, direction, mock_sync_connect):
        saved_query, dag, node = self._make_saved_query_with_node(f"{direction}_view")
        related_saved_query = DataWarehouseSavedQuery.objects.create(
            name=f"{direction}_related",
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
        )
        related_node = Node.objects.create(
            team=self.team,
            dag=dag,
            saved_query=related_saved_query,
            type=NodeType.VIEW,
        )
        source, target = (related_node, node) if direction == "upstream" else (node, related_node)
        Edge.objects.create(team=self.team, dag=dag, source=source, target=target)
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/",
            {"direction": direction},
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(set(response.json()["node_ids"]), {str(node.id), str(related_node.id)})
        mock_client.start_workflow.assert_called_once()
        self.assertEqual(mock_client.start_workflow.call_args.args[0], "data-modeling-execute-dag")
        self.assertEqual(
            set(mock_client.start_workflow.call_args.args[1]["node_ids"]),
            {str(node.id), str(related_node.id)},
        )
        self.assertFalse(mock_client.start_workflow.call_args.args[1]["managed_warehouse_only"])

    @parameterized.expand([("only_this_view", None), ("with_upstream", "upstream")])
    @patch("products.data_modeling.backend.logic.node_materialization.is_managed_warehouse_shadow_enabled")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_on_trino_starts_a_managed_warehouse_dag_run(self, _name, direction, mock_sync_connect, mock_eligible):
        saved_query, dag, node = self._make_saved_query_with_node("trino_view")
        related_saved_query = DataWarehouseSavedQuery.objects.create(
            name="trino_upstream", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        related_node = Node.objects.create(team=self.team, dag=dag, saved_query=related_saved_query, type=NodeType.VIEW)
        Edge.objects.create(team=self.team, dag=dag, source=related_node, target=node)
        mark_node_suspended(node, engine=DataModelingJobEngine.MANAGED_WAREHOUSE, reason="boom", job_id="job-1")
        node.save()
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJob.Status.COMPLETED,
            engine=DataModelingJobEngine.CLICKHOUSE,
        )
        mock_eligible.return_value = True
        mock_client = self._trino_client()
        mock_sync_connect.return_value = mock_client
        body: dict[str, Any] = {"engine": "trino"}
        if direction:
            body["direction"] = direction

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/", body
        )

        self.assertEqual(response.status_code, 200, response.content)
        expected = {str(node.id), str(related_node.id)} if direction else {str(node.id)}
        self.assertEqual(set(response.json()["node_ids"]), expected)
        mock_client.start_workflow.assert_called_once()
        call = mock_client.start_workflow.call_args
        self.assertEqual(call.args[0], "data-modeling-execute-dag")
        inputs = call.args[1]
        self.assertEqual(set(inputs["node_ids"]), expected)
        self.assertTrue(inputs["managed_warehouse_only"])
        self.assertTrue(inputs["shadow"])
        self.assertEqual(inputs["manually_triggered_by_id"], self.user.pk)
        self.assertTrue(call.kwargs["id"].startswith(f"execute-dag-trino-{dag.id}-manual-"))
        self.assertGreater(call.kwargs["start_delay"], timedelta(0))
        node.refresh_from_db()
        self.assertNotIn(DataModelingJobEngine.MANAGED_WAREHOUSE, suspension_state(node))

    @parameterized.expand(
        [
            ("trino_only_this_view", "trino", None),
            ("trino_downstream", "trino", "downstream"),
            ("clickhouse_downstream", "clickhouse", "downstream"),
        ]
    )
    @patch("products.data_modeling.backend.logic.node_materialization.is_managed_warehouse_shadow_enabled")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_of_a_view_that_names_the_window_start_starts(
        self, _name, engine, direction, mock_sync_connect, mock_eligible
    ):
        saved_query, _dag, _node = self._make_saved_query_with_node("windowed_view")
        saved_query.query = {
            "kind": "HogQLQuery",
            "query": "SELECT event, timestamp FROM events "
            "WHERE timestamp >= ifNull({incremental_window_start}, toDateTime('1970-01-01'))",
        }
        saved_query.save()
        mock_eligible.return_value = True
        mock_client = self._trino_client()
        mock_sync_connect.return_value = mock_client
        body: dict[str, Any] = {"engine": engine}
        if direction:
            body["direction"] = direction

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/", body
        )

        self.assertEqual(response.status_code, 200, response.content)
        mock_client.start_workflow.assert_called_once()

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_of_a_view_that_no_longer_resolves_is_a_bad_request_not_a_denial(self, mock_sync_connect):
        saved_query, _dag, _node = self._make_saved_query_with_node("broken_view")
        saved_query.query = {"kind": "HogQLQuery", "query": "SELECT a_column_that_was_renamed FROM events"}
        saved_query.save()
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        response = self.client.post(f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/")

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("a_column_that_was_renamed", response.json()["detail"])
        mock_client.start_workflow.assert_not_called()

    @patch("products.data_modeling.backend.logic.node_materialization.is_managed_warehouse_shadow_enabled")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_on_trino_without_a_managed_warehouse_is_forbidden(self, mock_sync_connect, mock_eligible):
        saved_query, _dag, _node = self._make_saved_query_with_node("no_warehouse_view")
        mock_eligible.return_value = False
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/", {"engine": "trino"}
        )

        self.assertEqual(response.status_code, 403, response.content)
        mock_client.start_workflow.assert_not_called()

    @patch("products.data_modeling.backend.logic.node_materialization.is_managed_warehouse_shadow_enabled")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_on_trino_checks_access_to_the_single_view(self, mock_sync_connect, mock_eligible):
        saved_query, _dag, _node = self._make_saved_query_with_node("restricted_view")
        mock_eligible.return_value = True
        mock_client = self._trino_client()
        mock_sync_connect.return_value = mock_client

        with patch(
            "products.data_modeling.backend.logic.node_materialization.UserAccessControl.check_access_level_for_object",
            return_value=False,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/",
                {"engine": "trino"},
            )

        self.assertEqual(response.status_code, 403, response.content)
        mock_client.start_workflow.assert_not_called()

    @patch("products.data_modeling.backend.logic.node_materialization.is_managed_warehouse_shadow_enabled")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_on_trino_while_a_selected_model_is_building_conflicts(self, mock_sync_connect, mock_eligible):
        saved_query, dag, node = self._make_saved_query_with_node("busy_view")
        mark_node_suspended(node, engine=DataModelingJobEngine.MANAGED_WAREHOUSE, reason="boom", job_id="job-1")
        node.save()
        mock_eligible.return_value = True
        mock_client = self._trino_client(frozenset({f"materialize-view-{dag.id}-{node.id}-trino"}))
        mock_client.count_workflows.return_value = mock.Mock(count=1)
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/",
            {"engine": "trino", "full_refresh": True},
        )

        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("busy_view", response.json()["detail"])
        mock_client.start_workflow.assert_not_called()
        node.refresh_from_db()
        self.assertIn(DataModelingJobEngine.MANAGED_WAREHOUSE, suspension_state(node))

    @parameterized.expand([("unrelated_model_building", False), ("build_state_unreadable", True)])
    @patch("products.data_modeling.backend.logic.node_materialization.is_managed_warehouse_shadow_enabled")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_on_trino_starts_unless_a_selected_model_is_building(
        self, _name, describe_fails, mock_sync_connect, mock_eligible
    ):
        saved_query, dag, node = self._make_saved_query_with_node("free_view")
        unrelated_saved_query = DataWarehouseSavedQuery.objects.create(
            name="unrelated_view", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        unrelated_node = Node.objects.create(
            team=self.team, dag=dag, saved_query=unrelated_saved_query, type=NodeType.VIEW
        )
        mock_eligible.return_value = True
        mock_client = self._trino_client(
            frozenset({f"materialize-view-{dag.id}-{unrelated_node.id}-trino"}), describe_fails=describe_fails
        )
        mock_client.count_workflows.return_value = mock.Mock(count=1)
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/", {"engine": "trino"}
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["node_ids"], [str(node.id)])
        mock_client.start_workflow.assert_called_once()

    @patch("products.data_modeling.backend.logic.node_materialization.is_managed_warehouse_shadow_enabled")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_manual_trino_runs_of_different_models_both_start(self, mock_sync_connect, mock_eligible):
        first_saved_query, dag, _first_node = self._make_saved_query_with_node("first_view")
        second_saved_query = DataWarehouseSavedQuery.objects.create(
            name="second_view", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        Node.objects.create(team=self.team, dag=dag, saved_query=second_saved_query, type=NodeType.VIEW)
        mock_eligible.return_value = True
        mock_client = self._trino_client()
        mock_sync_connect.return_value = mock_client

        for saved_query in (first_saved_query, second_saved_query):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/", {"engine": "trino"}
            )
            self.assertEqual(response.status_code, 200, response.content)

        workflow_ids = [call.kwargs["id"] for call in mock_client.start_workflow.call_args_list]
        self.assertEqual(len(set(workflow_ids)), 2)
        for workflow_id in workflow_ids:
            self.assertTrue(workflow_id.startswith(f"execute-dag-trino-{dag.id}-manual-"))

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_with_dependencies_requires_edit_access_to_every_view(self, mock_sync_connect):
        saved_query, dag, node = self._make_saved_query_with_node("readable_view")
        related_saved_query = DataWarehouseSavedQuery.objects.create(
            name="read_only_dependent",
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
        )
        related_node = Node.objects.create(team=self.team, dag=dag, saved_query=related_saved_query, type=NodeType.VIEW)
        Edge.objects.create(team=self.team, dag=dag, source=node, target=related_node)
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        with patch(
            "products.data_modeling.backend.logic.node_materialization.UserAccessControl.check_access_level_for_object",
            side_effect=lambda obj, required_level, **_: obj.id != related_saved_query.id,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/",
                {"direction": "downstream"},
            )

        self.assertEqual(response.status_code, 403, response.content)
        mock_client.start_workflow.assert_not_called()

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_without_backing_node_reports_the_failure(self, mock_sync_connect):
        saved_query = DataWarehouseSavedQuery.objects.create(
            name="orphan_view", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/run/",
        )

        self.assertEqual(response.status_code, 400, response.content)
        mock_client.start_workflow.assert_not_called()

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    @patch("products.data_modeling.backend.schedule.get_v2_scheduled_dag_ids")
    def test_materialize_on_v2_schedule_starts_initial_run(self, mock_v2_dags, mock_sync_connect):
        saved_query, dag, _node = self._make_saved_query_with_node("v2_matview")
        mock_v2_dags.return_value = {str(dag.id)}
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/materialize",
            )

        self.assertEqual(response.status_code, 200, response.content)
        mock_client.start_workflow.assert_called_once()
        self.assertEqual(mock_client.start_workflow.call_args[0][0], "data-modeling-materialize-view")
        saved_query.refresh_from_db()
        self.assertTrue(saved_query.is_materialized)

    @parameterized.expand(
        [
            ("v1", "019c4fca-ee53-0000-e7e4-fd76c23d5157-2026-08-13T04:30:00Z"),
            ("v2", "materialize-view-019e4ccb-8369-71dd-9270-9bf570948062-2026-08-13T04:30:00Z"),
        ]
    )
    @patch("products.data_warehouse.backend.presentation.views.saved_query.viewset.sync_connect")
    def test_cancel_cancels_the_workflow_recorded_on_the_running_job(
        self, _name: str, workflow_id: str, mock_sync_connect
    ):
        saved_query, _dag, _node = self._make_saved_query_with_node(f"cancel_view_{_name}")
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJob.Status.RUNNING,
            workflow_id=workflow_id,
            workflow_run_id="run-id-1",
        )
        mock_client = mock.MagicMock()
        mock_handle = AsyncMock()
        mock_client.get_workflow_handle.return_value = mock_handle
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/cancel/",
        )

        self.assertEqual(response.status_code, 200, response.content)
        mock_client.get_workflow_handle.assert_called_once_with(workflow_id, run_id="run-id-1")
        mock_handle.cancel.assert_awaited_once()
        saved_query.refresh_from_db()
        self.assertEqual(saved_query.status, DataWarehouseSavedQuery.Status.CANCELLED)

    @patch("products.data_warehouse.backend.presentation.views.saved_query.viewset.sync_connect")
    def test_cancel_is_rejected_when_no_job_is_running(self, mock_sync_connect):
        saved_query, _dag, _node = self._make_saved_query_with_node("idle_view")
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJob.Status.COMPLETED,
            workflow_id="materialize-view-already-done",
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/cancel/",
        )

        self.assertEqual(response.status_code, 400, response.content)
        mock_sync_connect.assert_not_called()

    @patch("products.data_warehouse.backend.presentation.views.saved_query.viewset.sync_connect")
    def test_cancel_attempts_every_running_workflow_when_one_fails(self, mock_sync_connect):
        saved_query, _dag, _node = self._make_saved_query_with_node("partial_cancel_view")
        for workflow_id in ("materialize-view-1-unreachable", "materialize-view-2-healthy"):
            DataModelingJob.objects.create(
                team=self.team,
                saved_query=saved_query,
                status=DataModelingJob.Status.RUNNING,
                workflow_id=workflow_id,
                workflow_run_id="run-id-1",
            )

        healthy_handle = AsyncMock()

        def handle_for(workflow_id, run_id=None):
            if workflow_id == "materialize-view-1-unreachable":
                raise RuntimeError("temporal refused the handle")
            return healthy_handle

        mock_client = mock.MagicMock()
        mock_client.get_workflow_handle.side_effect = handle_for
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/{saved_query.id}/cancel/",
        )

        self.assertEqual(response.status_code, 500, response.content)
        self.assertEqual(mock_client.get_workflow_handle.call_count, 2)
        healthy_handle.cancel.assert_awaited_once()
        saved_query.refresh_from_db()
        self.assertNotEqual(saved_query.status, DataWarehouseSavedQuery.Status.CANCELLED)


class TestSavedQueryDescription(APIBaseTest):
    def _base(self) -> str:
        return f"/api/environments/{self.team.id}/warehouse_saved_queries/"

    def _create(self, name: str = "revenue_view", description: str | None = None) -> dict:
        payload: dict[str, Any] = {"name": name, "query": {"kind": "HogQLQuery", "query": "SELECT 1 AS amount"}}
        if description is not None:
            payload["description"] = description
        response = self.client.post(self._base(), payload)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def _view_level_annotation(self, view_id: str) -> DataWarehouseSavedQueryColumnAnnotation | None:
        return (
            DataWarehouseSavedQueryColumnAnnotation.objects.for_team(self.team.id)
            .filter(saved_query_id=view_id, column_name="")
            .first()
        )

    def test_create_with_description_writes_user_edited_annotation_and_returns_it(self):
        view = self._create(description="Revenue per order, one row per order.")
        assert view["description"] == "Revenue per order, one row per order."
        annotation = self._view_level_annotation(view["id"])
        assert annotation is not None
        assert annotation.description == "Revenue per order, one row per order."
        assert annotation.is_user_edited is True

    def test_get_returns_view_description(self):
        view = self._create(description="What this view means.")
        response = self.client.get(f"{self._base()}{view['id']}/")
        assert response.status_code == 200, response.content
        assert response.json()["description"] == "What this view means."

    def test_update_description_only_upserts_and_is_returned(self):
        view = self._create()
        assert view["description"] is None
        patch = self.client.patch(f"{self._base()}{view['id']}/", {"description": "Set via update."})
        assert patch.status_code == 200, patch.content
        assert patch.json()["description"] == "Set via update."
        annotation = self._view_level_annotation(view["id"])
        assert annotation is not None and annotation.is_user_edited is True
        get = self.client.get(f"{self._base()}{view['id']}/")
        assert get.json()["description"] == "Set via update."

    def test_update_empty_description_clears_it(self):
        view = self._create(description="Initial.")
        patch = self.client.patch(f"{self._base()}{view['id']}/", {"description": ""})
        assert patch.status_code == 200, patch.content
        assert patch.json()["description"] is None
        assert self._view_level_annotation(view["id"]) is None

    def test_update_without_description_leaves_it_untouched(self):
        view = self._create(description="Keep me.")
        patch = self.client.patch(f"{self._base()}{view['id']}/", {"name": "renamed_view"})
        assert patch.status_code == 200, patch.content
        assert patch.json()["description"] == "Keep me."

    def test_per_column_description_round_trips_into_columns(self):
        view = self._create()
        column_name = self.client.get(f"{self._base()}{view['id']}/").json()["columns"][0]["name"]
        annotate = self.client.post(
            f"/api/projects/{self.team.id}/saved_query_column_annotations/",
            {"saved_query": view["id"], "column_name": column_name, "description": "The order amount in cents."},
        )
        assert annotate.status_code == 201, annotate.content
        columns = self.client.get(f"{self._base()}{view['id']}/").json()["columns"]
        described = {c["name"]: c.get("description") for c in columns}
        assert described[column_name] == "The order amount in cents."

    def test_list_includes_view_description(self):
        self._create(name="described_view", description="Listed description.")
        results = self.client.get(self._base()).json()["results"]
        described = {v["name"]: v.get("description") for v in results}
        assert described["described_view"] == "Listed description."


class TestSavedQueryStateComesFromTheServingRun(APIBaseTest):
    """The serializer reports run state from the newest serving run, not the frozen v1 columns."""

    def _view(self, name: str, **column_state) -> DataWarehouseSavedQuery:
        return DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=name,
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS a"},
            created_by=self.user,
            **column_state,
        )

    def _run(self, view, status, *, minutes_ago=1, error=None, engine=None):
        return DataModelingJob.objects.create(
            team=self.team,
            saved_query=view,
            status=status,
            error=error,
            engine=engine or DataModelingJobEngine.CLICKHOUSE,
            last_run_at=timezone.now() - timedelta(minutes=minutes_ago),
        )

    def _detail(self, view) -> dict:
        response = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/{view.id}/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def _from_list(self, view) -> dict:
        response = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/")
        self.assertEqual(response.status_code, 200, response.content)
        return next(row for row in response.json()["results"] if row["id"] == str(view.id))

    def _edited_after_its_run(self, view) -> None:
        # update() skips auto_now, which is the only way to place the edit after the run
        DataWarehouseSavedQuery.objects.filter(id=view.id).update(updated_at=timezone.now())

    def test_the_newest_run_reports_the_failure_the_frozen_columns_never_saw(self):
        view = self._view("blank_columns")
        self._run(view, DataModelingJob.Status.FAILED, error="Query exceeded timeout limit")

        body = self._detail(view)

        self.assertEqual(body["status"], "Failed")
        self.assertEqual(body["latest_error"], "Query exceeded timeout limit")

    def test_a_view_that_recovered_stops_reporting_its_old_failure(self):
        view = self._view(
            "recovered",
            status=DataWarehouseSavedQuery.Status.FAILED,
            latest_error="months ago, under v1",
        )
        self._run(view, DataModelingJob.Status.FAILED, minutes_ago=90, error="months ago, under v1")
        self._run(view, DataModelingJob.Status.COMPLETED, minutes_ago=5)

        body = self._detail(view)

        self.assertEqual(body["status"], "Completed")
        self.assertIsNone(body["latest_error"])

    def test_a_managed_warehouse_shadow_does_not_stand_in_for_the_serving_run(self):
        view = self._view("shadowed")
        self._run(view, DataModelingJob.Status.FAILED, minutes_ago=30, error="the real failure")
        self._run(
            view,
            DataModelingJob.Status.COMPLETED,
            minutes_ago=1,
            engine=DataModelingJobEngine.MANAGED_WAREHOUSE,
        )

        body = self._detail(view)

        self.assertEqual(body["status"], "Failed")
        self.assertEqual(body["latest_error"], "the real failure")

    def test_modified_survives_while_the_edit_is_newer_than_the_run(self):
        view = self._view("edited_since", status=DataWarehouseSavedQuery.Status.MODIFIED)
        self._run(view, DataModelingJob.Status.COMPLETED, minutes_ago=10)
        self._edited_after_its_run(view)

        self.assertEqual(self._detail(view)["status"], "Modified")

    def test_modified_is_answered_by_a_run_that_happened_after_the_edit(self):
        view = self._view("materialized_since", status=DataWarehouseSavedQuery.Status.MODIFIED)
        self._edited_after_its_run(view)
        self._run(view, DataModelingJob.Status.COMPLETED, minutes_ago=0)

        self.assertEqual(self._detail(view)["status"], "Completed")

    def test_modified_survives_when_the_view_has_never_run(self) -> None:
        view = self._view("never_ran", status=DataWarehouseSavedQuery.Status.MODIFIED)

        self.assertEqual(self._detail(view)["status"], "Modified")

    def test_cancelled_survives_when_the_view_has_never_run(self) -> None:
        view = self._view("cancelled_never_ran", status=DataWarehouseSavedQuery.Status.CANCELLED)

        self.assertEqual(self._detail(view)["status"], "Cancelled")

    @parameterized.expand(
        [
            (DataWarehouseSavedQuery.Status.FAILED,),
            (DataWarehouseSavedQuery.Status.RUNNING,),
            (DataWarehouseSavedQuery.Status.COMPLETED,),
        ]
    )
    def test_a_run_state_no_code_path_writes_any_more_is_not_reported(self, frozen_status: str) -> None:
        view = self._view(
            f"frozen_{frozen_status}",
            status=frozen_status,
            latest_error="Table reference no longer exists for model.",
            last_run_at=timezone.now() - timedelta(days=90),
        )

        body = self._detail(view)

        self.assertIsNone(body["status"])
        self.assertIsNone(body["latest_error"])
        self.assertIsNone(body["last_run_at"])

    def test_the_list_route_agrees_with_the_detail_route(self):
        # the two read through different halves of _serving_run: prefetch on list, lookup on detail
        view = self._view("both_routes", status=DataWarehouseSavedQuery.Status.FAILED, latest_error="stale")
        self._run(view, DataModelingJob.Status.COMPLETED, minutes_ago=2)

        detail, listed = self._detail(view), self._from_list(view)

        self.assertEqual(detail["status"], listed["status"])
        self.assertEqual(detail["latest_error"], listed["latest_error"])
        self.assertEqual(listed["status"], "Completed")

    def test_the_detail_route_reads_the_serving_run_once(self):
        view = self._view("detail_view")
        self._run(view, DataModelingJob.Status.FAILED, minutes_ago=5, error="new failure")

        with CaptureQueriesContext(connection) as queries:
            body = self._detail(view)

        self.assertEqual((body["status"], body["latest_error"]), ("Failed", "new failure"))
        job_table = DataModelingJob._meta.db_table
        job_selects = [q["sql"] for q in queries.captured_queries if f'FROM "{job_table}" WHERE' in q["sql"]]
        self.assertEqual(len(job_selects), 1, job_selects)

    def test_the_list_reads_only_the_newest_clickhouse_run_of_each_view(self):
        recovered = self._view("recovered_view")
        self._run(recovered, DataModelingJob.Status.FAILED, minutes_ago=60, error="old failure")
        self._run(recovered, DataModelingJob.Status.COMPLETED, minutes_ago=5)
        broken = self._view("broken_view")
        self._run(broken, DataModelingJob.Status.COMPLETED, minutes_ago=60)
        self._run(broken, DataModelingJob.Status.FAILED, minutes_ago=5, error="new failure")
        self._run(
            broken, DataModelingJob.Status.COMPLETED, minutes_ago=1, engine=DataModelingJobEngine.MANAGED_WAREHOUSE
        )
        never_ran = self._view("never_ran_view")

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"/api/environments/{self.team.id}/warehouse_saved_queries/")

        self.assertEqual(response.status_code, 200, response.content)
        listed = {row["id"]: (row["status"], row["latest_error"]) for row in response.json()["results"]}
        self.assertEqual(
            listed,
            {
                str(recovered.id): ("Completed", None),
                str(broken.id): ("Failed", "new failure"),
                str(never_ran.id): (None, None),
            },
        )
        job_table = DataModelingJob._meta.db_table
        job_selects = [q["sql"] for q in queries.captured_queries if f'FROM "{job_table}" WHERE' in q["sql"]]
        self.assertEqual(job_selects, [])
