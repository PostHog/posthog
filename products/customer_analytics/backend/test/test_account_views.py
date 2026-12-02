import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status

from posthog.hogql.database.database import Database
from posthog.hogql.database.sources_cache import clear_sources_cache
from posthog.hogql.direct_connection import INVALID_CONNECTION_ID_ERROR
from posthog.hogql.printer import prepare_and_print_ast

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, PersonalAPIKey, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.models.access_control import AccessControl
from products.customer_analytics.backend.facade.enums import AccountViewEngine
from products.customer_analytics.backend.logic.account_views import (
    InvalidAccountViewContent,
    validate_account_view_content,
    validate_sql_query_widget_config,
)
from products.customer_analytics.backend.models import Account, AccountView
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSchema,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType


def account_view_content(*components: str) -> dict:
    return {
        "type": "doc",
        "content": [
            {
                "type": "ph-markdown-notebook",
                "attrs": {"nodeId": "markdown-notebook-v2", "markdown": "\n\n".join(components)},
            }
        ],
    }


INVALID_SQL_CONNECTION_IDS: list[object] = [
    None,
    "",
    " ",
    "not-a-uuid",
    "11111111111141118111111111111111",
    123,
    True,
    {},
    [],
]


def dashboard_view_content(**tab_fields: object) -> dict:
    return {
        "version": 2,
        "title": "Account board",
        "tabs": [
            {
                "id": "overview",
                "title": "Overview",
                "tiles": [
                    {
                        "id": "section",
                        "place": {"x": 0, "y": 0, "w": 24, "h": 6},
                        "panel": {
                            "type": "section",
                            "title": "Health",
                            "tiles": [
                                {
                                    "id": "notes",
                                    "place": {"x": 0, "y": 0, "w": 12, "h": 8},
                                    "panel": {"type": "markdown", "title": "Notes", "config": {"text": ""}},
                                }
                            ],
                        },
                    }
                ],
                **tab_fields,
            }
        ],
    }


class TestAccountViewContentValidation(SimpleTestCase):
    def test_dashboard_view_text_content_holds_tab_and_nested_tile_titles(self) -> None:
        _, text_content = validate_account_view_content(
            dashboard_view_content(), engine=AccountViewEngine.DASHBOARDS_V2
        )
        assert text_content == "Overview\nHealth\nNotes"

    @parameterized.expand(
        [
            ("version_not_int", {**dashboard_view_content(), "version": "2"}),
            ("no_tabs", {**dashboard_view_content(), "tabs": []}),
            ("tab_without_tiles", {**dashboard_view_content(), "tabs": [{"id": "a", "title": "A"}]}),
            ("nested_identity_key", dashboard_view_content(config={"filters": [{"external_id": "customer-1"}]})),
        ]
    )
    def test_rejects_invalid_dashboard_view(self, _name: str, content: dict) -> None:
        with self.assertRaises(InvalidAccountViewContent):
            validate_account_view_content(content, engine=AccountViewEngine.DASHBOARDS_V2)

    @parameterized.expand([(50, True), (51, False)])
    def test_component_count_limit(self, count: int, valid: bool) -> None:
        content = account_view_content(*(f'<Usage nodeId="usage-{index}" />' for index in range(count)))
        if valid:
            validate_account_view_content(content)
        else:
            with self.assertRaises(InvalidAccountViewContent) as error:
                validate_account_view_content(content)
            assert error.exception.errors == ["Account views support up to 50 components."]

    @parameterized.expand([(10, True), (11, False)])
    def test_sql_component_count_limit(self, count: int, valid: bool) -> None:
        config = json.dumps({"query": "SELECT name FROM system.accounts WHERE external_id = {account_external_id}"})
        content = account_view_content(
            *(f'<SqlQuery nodeId="sql-{index}" config={{{config}}} />' for index in range(count))
        )
        if valid:
            validate_account_view_content(content)
        else:
            with self.assertRaises(InvalidAccountViewContent) as error:
                validate_account_view_content(content)
            assert error.exception.errors == ["Account views support up to 10 SQL query components."]

    @parameterized.expand(
        [
            ("unknown_native_key", {"properties": [{"kind": "account", "key": "arbitrary_key"}]}),
            ("account_name", {"properties": [{"kind": "account", "key": "name"}]}),
            ("invalid_id", {"properties": [{"kind": "custom_property", "id": "not-a-uuid"}]}),
            (
                "unhyphenated_id",
                {"properties": [{"kind": "custom_property", "id": "11111111111141118111111111111111"}]},
            ),
            (
                "unsupported_uuid_version",
                {"properties": [{"kind": "relationship", "id": "11111111-1111-9111-8111-111111111111"}]},
            ),
            ("unknown_source", {"properties": [{"kind": "sidebar", "id": "11111111-1111-4111-8111-111111111111"}]}),
            ("duplicate", {"properties": [{"kind": "account", "key": "known_emails"}] * 2}),
            ("wrong_shape", {"properties": "website_domain"}),
            ("extra_reference_field", {"properties": [{"kind": "account", "key": "billing_id", "value": "ignored"}]}),
            ("extra_config_field", {"sidebar_pins": []}),
        ]
    )
    def test_rejects_invalid_properties_config(self, _name: str, config: dict) -> None:
        with self.assertRaises(InvalidAccountViewContent):
            validate_account_view_content(
                account_view_content(f'<Properties nodeId="properties-one" config={{{json.dumps(config)}}} />')
            )

    @parameterized.expand([(50, None), (51, "Properties config must contain a list of up to 50 properties.")])
    def test_properties_selection_limit(self, count: int, expected_error: str | None) -> None:
        config = {
            "properties": [
                {"kind": "custom_property", "id": f"00000000-0000-4000-8000-{index:012x}"} for index in range(count)
            ]
        }
        content = account_view_content(f'<Properties nodeId="properties-one" config={{{json.dumps(config)}}} />')
        if expected_error is None:
            assert validate_account_view_content(content) == (content, "Properties")
        else:
            with self.assertRaises(InvalidAccountViewContent) as context:
                validate_account_view_content(content)
            assert context.exception.errors == [f"Component 1: {expected_error}"]

    @parameterized.expand(
        [
            (
                '<SessionReplays nodeId="replay-one" title="Recent recordings" config={{"dateRange":{"date_from":"-7d","date_to":null}}} />',
                "Recent recordings",
            ),
            ('<Automations nodeId="automations-one" span={6} />', "Automations"),
            ('<Context nodeId="context-one" span={12} />', "Context"),
            ('<DotMatrix nodeId="matrix-one" span={6} />', "Dot matrix"),
        ]
    )
    def test_accepts_account_widget(self, component: str, expected_text: str) -> None:
        content = account_view_content(component)
        validated, text_content = validate_account_view_content(content)
        self.assertEqual(validated, content)
        self.assertEqual(text_content, expected_text)

    @parameterized.expand(
        [
            ("unsupported_field", {"query": "SELECT 1"}),
            ("unknown_dataset", {"dataset": "production"}),
            ("wrong_dataset_type", {"dataset": {}}),
            ("unknown_mode", {"mode": "users"}),
            ("wrong_mode_type", {"mode": []}),
            ("wrong_selection_shape", {"selectedSeries": "product"}),
            ("wrong_selection_key_type", {"selectedSeries": [1]}),
            ("empty_selection_key", {"selectedSeries": [""]}),
            ("long_selection_key", {"selectedSeries": ["x" * 129]}),
            ("duplicate_selection_key", {"selectedSeries": ["replay", "replay"]}),
            ("too_many_selection_keys", {"selectedSeries": [str(index) for index in range(65)]}),
            ("identity", {"accountId": "example-account"}),
            ("weeks_out_of_range", {"weeks": 3}),
            ("duplicate_metric_id", {"metricIds": ["m", "m"]}),
            ("unknown_source_kind", {"source": {"kind": "warehouse"}}),
            ("preset_source_with_query", {"source": {"kind": "product_usage", "query": "SELECT 1"}}),
            ("hogql_source_without_mapping", {"source": {"kind": "hogql", "query": "SELECT 1"}}),
            (
                "hogql_source_blank_query",
                {"source": {"kind": "hogql", "query": " ", "mapping": {"row": "a", "column": "b"}}},
            ),
            (
                "hogql_source_mapping_without_column",
                {"source": {"kind": "hogql", "query": "SELECT 1", "mapping": {"row": "a", "size": "b"}}},
            ),
        ]
    )
    def test_rejects_invalid_dot_matrix_config(self, _name: str, config: dict) -> None:
        with self.assertRaises(InvalidAccountViewContent):
            validate_account_view_content(
                account_view_content(f'<DotMatrix nodeId="matrix-one" config={{{json.dumps(config)}}} />')
            )

    @parameterized.expand(
        [
            ({},),
            ({"dataset": "ci", "mode": "count", "selectedSeries": ["build", "test"]},),
            ({"weeks": 12, "metricIds": ["metric-one"], "selectedSeries": ["metric-one"]},),
            ({"source": None},),
            ({"source": {"kind": "product_usage"}},),
            ({"source": {"kind": "hogql", "query": "SELECT 1", "mapping": {"row": "person", "column": "week"}}},),
            (
                {
                    "source": {
                        "kind": "hogql",
                        "query": "SELECT 1",
                        "mapping": {"row": "person", "column": "week", "user": "person_id", "rowLabel": "email"},
                    }
                },
            ),
        ]
    )
    def test_accepts_dot_matrix_config(self, config: dict) -> None:
        content = account_view_content(f'<DotMatrix nodeId="matrix-one" config={{{json.dumps(config)}}} />')
        self.assertEqual(validate_account_view_content(content), (content, "Dot matrix"))

    @parameterized.expand(
        [
            *[
                (
                    case["name"],
                    {"query": case["query"]},
                    None
                    if case["valid"]
                    else case.get(
                        "error", "SQL query must use {account_external_id} to filter results to the current account."
                    ),
                )
                for case in json.loads(
                    (Path(__file__).parents[2] / "frontend/components/Accounts/accountSqlQuery.test.json").read_text()
                )
            ],
            (
                "invalid_sql",
                {"query": "select * from engagements where"},
                "Enter a valid SQL query.",
            ),
            ("blank", {"query": "  "}, "SQL query config needs a query."),
            ("not_a_string", {"query": 1}, "SQL query config needs a query."),
            (
                "connection",
                {
                    "query": "SELECT account_id FROM engagements WHERE account_id = {account_external_id}",
                    "connectionId": "11111111-1111-4111-8111-111111111111",
                    "visualization": {"display": "ActionsTable"},
                },
                None,
            ),
            (
                "unscoped_connection_query",
                {
                    "query": "SELECT account_id FROM engagements",
                    "connectionId": "11111111-1111-4111-8111-111111111111",
                },
                "SQL query must use {account_external_id} to filter results to the current account.",
            ),
            *[
                (
                    f"invalid_connection_{index}",
                    {
                        "query": "SELECT account_id FROM engagements WHERE account_id = {account_external_id}",
                        "connectionId": connection_id,
                    },
                    "SQL connectionId must be a UUID string. Choose a connection again.",
                )
                for index, connection_id in enumerate(INVALID_SQL_CONNECTION_IDS)
            ],
            (
                "extra_field",
                {"query": "select {account_external_id}", "limit": 10},
                "SQL query config must contain only a query, an optional connection, and optional visualization settings.",
            ),
        ]
    )
    def test_sql_query_config(self, _name: str, config: dict, expected_error: str | None) -> None:
        content = account_view_content(f'<SqlQuery nodeId="sql-one" config={{{json.dumps(config)}}} />')
        if expected_error is None:
            assert validate_account_view_content(content) == (content, "SQL query")
        else:
            with self.assertRaises(InvalidAccountViewContent) as context:
                validate_account_view_content(content)
            assert context.exception.errors == [f"Component 1: {expected_error}"]

    @parameterized.expand(
        [
            (20, ["_H", 1, 32, "input", 1, 1, 32, "value", 1, 1, 11, 38], None),
            (
                21,
                ["_H", 1, 32, "input", 1, 1, 32, "value", 1, 1, 11, 38],
                "SQL tables support up to 20 conditional formatting rules. Remove extra rules.",
            ),
            (1, ["bad"], "SQL conditional formatting bytecode is invalid. Recreate the formatting rule."),
            (1, ["_H", 1], "SQL conditional formatting bytecode is invalid. Recreate the formatting rule."),
            (1, ["_H", 1, 39, -2], "SQL conditional formatting bytecode is invalid. Recreate the formatting rule."),
            (
                1,
                ["_H", 1, *([0] * 255)],
                "SQL conditional formatting bytecode is invalid. Recreate the formatting rule.",
            ),
        ]
    )
    def test_sql_formatting_limits(self, count: int, bytecode: list, expected_error: str | None) -> None:
        config = {
            "query": "SELECT name FROM system.accounts WHERE external_id = {account_external_id}",
            "visualization": {
                "display": "ActionsTable",
                "tableSettings": {
                    "conditionalFormatting": [
                        {
                            "id": str(index),
                            "columnName": "name",
                            "input": "example",
                            "color": "#FFADAD",
                            "templateId": "equals",
                            "bytecode": bytecode,
                        }
                        for index in range(count)
                    ]
                },
            },
        }
        assert validate_sql_query_widget_config(config) == ([] if expected_error is None else [expected_error])

    def test_rejects_span_outside_twelve_columns(self) -> None:
        with self.assertRaises(InvalidAccountViewContent) as context:
            validate_account_view_content(account_view_content('<Usage nodeId="usage-one" span={13} />'))

        self.assertEqual(context.exception.errors, ["Component 1 span must be an integer from 1 to 12."])


class TestAccountViews(APIBaseTest):
    def _create_sql_source(
        self, *, team: Team | None = None, source_type: str = ExternalDataSourceType.CLICKHOUSE
    ) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team=team or self.team,
            source_type=source_type,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "example.com", "database": "example", "schema": "public", "catalog": "example"},
        )

    def _create_sql_table(
        self, source: ExternalDataSource, column_name: str = "account_id", *, table_name: str = "engagements"
    ) -> DataWarehouseTable:
        table = DataWarehouseTable.objects.create(
            team=source.team,
            name=table_name,
            format="Parquet",
            external_data_source=source,
            url_pattern="direct://clickhouse",
            columns={column_name: {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}},
        )
        ExternalDataSchema.objects.create(team=source.team, source=source, table=table, name=table_name)
        return table

    @parameterized.expand(
        [
            ("wrong_team", status.HTTP_403_FORBIDDEN, INVALID_CONNECTION_ID_ERROR),
            ("deleted", status.HTTP_403_FORBIDDEN, INVALID_CONNECTION_ID_ERROR),
            ("missing", status.HTTP_403_FORBIDDEN, INVALID_CONNECTION_ID_ERROR),
            (
                "raw_only",
                status.HTTP_403_FORBIDDEN,
                "SQL account widgets require a connection with HogQL support. Choose another connection.",
            ),
            ("direct_disabled", status.HTTP_403_FORBIDDEN, INVALID_CONNECTION_ID_ERROR),
            (
                "warehouse_query",
                status.HTTP_403_FORBIDDEN,
                "The SQL query must be valid and accessible to the person saving it.",
            ),
            (
                "malformed",
                status.HTTP_400_BAD_REQUEST,
                "SQL connectionId must be a UUID string. Choose a connection again.",
            ),
        ]
    )
    @patch("products.customer_analytics.backend.logic.account_views.ACCOUNT_VIEW_SQL_VALIDATION_SECONDS", 60)
    def test_sql_widget_rejects_unavailable_connection(
        self, source_state: str, expected_status: int, expected_error: str
    ) -> None:
        source_team = Team.objects.create(organization=self.organization) if source_state == "wrong_team" else self.team
        source_type = (
            ExternalDataSourceType.BIGQUERY if source_state == "raw_only" else ExternalDataSourceType.CLICKHOUSE
        )
        source = self._create_sql_source(team=source_team, source_type=source_type)
        self._create_sql_table(source)
        if source_state == "deleted":
            source.deleted = True
            source.save()
        elif source_state == "direct_disabled":
            source.access_method = ExternalDataSource.AccessMethod.WAREHOUSE
            source.direct_query_enabled = False
            source.save()
        connection_id = (
            "not-a-uuid" if source_state == "malformed" else str(uuid4() if source_state == "missing" else source.id)
        )
        query = (
            "SELECT name FROM system.accounts WHERE external_id = {account_external_id}"
            if source_state == "warehouse_query"
            else "SELECT account_id FROM engagements WHERE account_id = {account_external_id}"
        )
        content = account_view_content(
            f'<SqlQuery nodeId="sql-one" config={{{json.dumps({"query": query, "connectionId": connection_id})}}} />'
        )

        response = self.client.post(self.endpoint, {"name": "SQL view", "content": content}, format="json")

        assert response.status_code == expected_status, response.json()
        assert expected_error in str(response.json())
        assert not AccountView.objects.for_team(self.team.id).filter(name="SQL view").exists()

    @parameterized.expand(
        [
            ExternalDataSourceType.CLICKHOUSE,
            ExternalDataSourceType.POSTGRES,
            ExternalDataSourceType.MYSQL,
            ExternalDataSourceType.SNOWFLAKE,
            ExternalDataSourceType.REDSHIFT,
            ExternalDataSourceType.TRINO,
            ExternalDataSourceType.MOTHERDUCK,
        ]
    )
    @patch("products.customer_analytics.backend.logic.account_views.ACCOUNT_VIEW_SQL_VALIDATION_SECONDS", 60)
    def test_sql_widget_accepts_hogql_connection_engines(self, source_type: str) -> None:
        source = self._create_sql_source(source_type=source_type)
        self._create_sql_table(source)
        config = {
            "query": "SELECT account_id FROM engagements WHERE account_id = {account_external_id}",
            "connectionId": str(source.id),
        }
        content = account_view_content(f'<SqlQuery nodeId="sql-one" config={{{json.dumps(config)}}} />')

        response = self.client.post(self.endpoint, {"name": "SQL view", "content": content}, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()

    @parameterized.expand(["external_data_source", "warehouse_table"])
    @patch("products.customer_analytics.backend.logic.account_views.ACCOUNT_VIEW_SQL_VALIDATION_SECONDS", 60)
    def test_sql_widget_connection_checks_saving_user_access(self, resource: str) -> None:
        source = self._create_sql_source()
        table = self._create_sql_table(source)
        self._create_sql_table(source, table_name="public_engagements")
        membership = OrganizationMembership.objects.get(user=self.editor, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=str(source.id if resource == "external_data_source" else table.id),
            access_level="none",
            organization_member=membership,
        )
        content = account_view_content(
            *(
                f'<SqlQuery nodeId="sql-{index}" config={{{json.dumps({"query": f"SELECT account_id FROM {name} WHERE account_id = {{account_external_id}}", "connectionId": str(source.id)})}}} />'
                for index, name in enumerate(["public_engagements", "engagements"])
            )
        )

        with patch("posthog.hogql.database.database._evaluate_warehouse_access_control_flag", return_value=True):
            allowed_response = self.client.post(
                self.endpoint, {"name": "Allowed SQL view", "content": content}, format="json"
            )
            assert allowed_response.status_code == status.HTTP_201_CREATED, allowed_response.json()
            self.client.force_login(self.editor)
            response = self.client.post(self.endpoint, {"name": "SQL view", "content": content}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not AccountView.objects.for_team(self.team.id).filter(name="SQL view").exists()

    @parameterized.expand(
        [
            ("same_source", status.HTTP_201_CREATED),
            ("matching_source", status.HTTP_201_CREATED),
            ("different_columns", status.HTTP_403_FORBIDDEN),
            ("matching_source_distinct_query", status.HTTP_201_CREATED),
            ("different_columns_distinct_query", status.HTTP_403_FORBIDDEN),
            ("invalid_second_query", status.HTTP_403_FORBIDDEN),
            ("warehouse", status.HTTP_403_FORBIDDEN),
        ]
    )
    @patch("products.customer_analytics.backend.logic.account_views.ACCOUNT_VIEW_SQL_VALIDATION_SECONDS", 60)
    def test_sql_widgets_authorize_each_query_per_connection(self, second_source: str, expected_status: int) -> None:
        source = self._create_sql_source()
        self._create_sql_table(source)
        first_config = {
            "query": "SELECT account_id FROM engagements WHERE account_id = {account_external_id}",
            "connectionId": str(source.id),
            "visualization": {"display": "ActionsTable", "tableSettings": {"pinnedColumns": ["account_id"]}},
        }
        second_config = {**first_config}
        if second_source == "warehouse":
            second_config.pop("connectionId")
        elif second_source == "invalid_second_query":
            second_config["query"] = "SELECT missing_column FROM engagements WHERE account_id = {account_external_id}"
        elif second_source != "same_source":
            other_source = self._create_sql_source()
            self._create_sql_table(
                other_source, "other_account_id" if second_source.startswith("different_columns") else "account_id"
            )
            second_config["connectionId"] = str(other_source.id)
            if second_source.endswith("distinct_query"):
                second_config["query"] = (
                    "SELECT count(account_id) FROM engagements WHERE account_id = {account_external_id}"
                )
        content = account_view_content(
            *(
                f'<SqlQuery nodeId="sql-{index}" config={{{json.dumps(config)}}} />'
                for index, config in enumerate([first_config, second_config])
            )
        )

        response = self.client.post(self.endpoint, {"name": "SQL view", "content": content}, format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_201_CREATED:
            assert AccountView.objects.for_team(self.team.id).get(id=response.json()["id"]).content == content
        else:
            assert not AccountView.objects.for_team(self.team.id).filter(name="SQL view").exists()

    @patch("products.customer_analytics.backend.logic.account_views.ACCOUNT_VIEW_SQL_VALIDATION_SECONDS", 60)
    def test_sql_widget_connection_uses_fresh_catalog(self) -> None:
        source = self._create_sql_source()
        self.addCleanup(clear_sources_cache)
        Database.create_for(team=self.team, user=self.user, connection_id=str(source.id), use_cached_sources=True)
        table = self._create_sql_table(source)
        config = {
            "query": "SELECT account_id FROM engagements WHERE account_id = {account_external_id}",
            "connectionId": str(source.id),
        }
        content = account_view_content(f'<SqlQuery nodeId="sql-one" config={{{json.dumps(config)}}} />')

        response = self.client.post(self.endpoint, {"name": "SQL view", "content": content}, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert AccountView.objects.for_team(self.team.id).get(id=response.json()["id"]).content == content

        table.columns = {"other_account_id": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}}
        table.save()
        response = self.client.post(self.endpoint, {"name": "Changed SQL view", "content": content}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not AccountView.objects.for_team(self.team.id).filter(name="Changed SQL view").exists()

    @parameterized.expand([False, True])
    @patch("products.customer_analytics.backend.logic.account_views.ACCOUNT_VIEW_SQL_VALIDATION_SECONDS", 60)
    def test_sql_widgets_share_one_catalog_per_save(self, use_connection: bool) -> None:
        connection_config = {}
        queries = [
            "SELECT name FROM system.accounts WHERE external_id = {account_external_id}",
            "SELECT external_id FROM system.accounts WHERE external_id = {account_external_id}",
        ]
        if use_connection:
            source = self._create_sql_source()
            self._create_sql_table(source)
            connection_config = {"connectionId": str(source.id)}
            queries = [
                "SELECT account_id FROM engagements WHERE account_id = {account_external_id}",
                "SELECT count() FROM engagements WHERE account_id = {account_external_id}",
            ]
        content = account_view_content(
            *(
                f'<SqlQuery nodeId="sql-{index}" config={{{json.dumps({"query": query, **connection_config})}}} />'
                for index, query in enumerate(queries)
            )
        )
        with patch.object(Database, "create_for", wraps=Database.create_for) as create_catalog:
            response = self.client.post(self.endpoint, {"name": "SQL view", "content": content}, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert create_catalog.call_count == 1
        assert AccountView.objects.for_team(self.team.id).get(id=response.json()["id"]).content == content

    @parameterized.expand(
        [(use_connection, boundary) for use_connection in [False, True] for boundary in ["catalog", "compiler"]]
    )
    @patch("products.customer_analytics.backend.logic.account_views.ACCOUNT_VIEW_SQL_VALIDATION_SECONDS", 5)
    def test_sql_validation_deadline_prevents_saving(self, use_connection: bool, boundary: str) -> None:
        connection_config = {}
        query = "SELECT name FROM system.accounts WHERE external_id = {account_external_id}"
        if use_connection:
            source = self._create_sql_source()
            self._create_sql_table(source)
            connection_config = {"connectionId": str(source.id)}
            query = "SELECT account_id FROM engagements WHERE account_id = {account_external_id}"
        content = account_view_content(
            *(
                f'<SqlQuery nodeId="sql-{index}" config={{{json.dumps({"query": f"{query} LIMIT {index + 1}", **connection_config})}}} />'
                for index in range(3)
            )
        )
        clock = [0]
        create_catalog = Database.create_for

        def load_catalog(*args: Any, **kwargs: Any) -> Database:
            database = create_catalog(*args, **kwargs)
            if boundary == "catalog":
                clock[0] = 6
            return database

        def compile_query(*args: Any, **kwargs: Any) -> object:
            result = prepare_and_print_ast(*args, **kwargs)
            if boundary == "compiler":
                clock[0] += 3
            return result

        with (
            patch("products.customer_analytics.backend.logic.account_views.monotonic", side_effect=lambda: clock[0]),
            patch.object(Database, "create_for", side_effect=load_catalog),
            patch("posthog.hogql.metadata.prepare_and_print_ast", side_effect=compile_query),
        ):
            response = self.client.post(self.endpoint, {"name": "SQL view", "content": content}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "SQL validation took too long" in str(response.json())
        assert not AccountView.objects.for_team(self.team.id).filter(name="SQL view").exists()

    @parameterized.expand(
        [
            (can_query, expected_status, use_connection)
            for can_query, expected_status in [(False, status.HTTP_403_FORBIDDEN), (True, status.HTTP_201_CREATED)]
            for use_connection in [False, True]
        ]
    )
    @patch("products.customer_analytics.backend.logic.account_views.ACCOUNT_VIEW_SQL_VALIDATION_SECONDS", 60)
    def test_sql_widget_writes_require_query_scope(
        self, can_query: bool, expected_status: int, use_connection: bool
    ) -> None:
        view = self._create()
        config = {"query": "SELECT name FROM system.accounts WHERE external_id = {account_external_id}"}
        if use_connection:
            source = self._create_sql_source()
            self._create_sql_table(source)
            config = {
                "query": "SELECT account_id FROM engagements WHERE account_id = {account_external_id}",
                "connectionId": str(source.id),
            }
        content = account_view_content(f'<SqlQuery nodeId="sql-one" config={{{json.dumps(config)}}} />')
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Account view editor",
            secure_value=hash_key_value(token),
            scopes=["account:read", "account:write", *(["query:read"] if can_query else [])],
        )
        self.client.logout()
        response = self.client.post(
            self.endpoint,
            {"name": "SQL view", "content": content},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == expected_status, response.json()

        response = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {"version": view["version"], "content": content},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == (status.HTTP_200_OK if can_query else status.HTTP_403_FORBIDDEN), response.json()
        saved = AccountView.objects.for_team(self.team.id).get(id=view["id"])
        assert saved.content == (content if can_query else view["content"])

    def test_sql_widget_write_checks_referenced_resources(self) -> None:
        credential = DataWarehouseCredential.objects.create(
            team=self.team, access_key="example-key", access_secret="example-secret"
        )
        table = DataWarehouseTable.objects.create(
            team=self.team,
            name="example_engagements",
            format="Parquet",
            credential=credential,
            url_pattern="https://example.com/data/*",
            columns={"account_id": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True}},
        )
        self.client.force_login(self.editor)
        content = account_view_content(
            '<SqlQuery nodeId="sql-one" config={{"query":"SELECT account_id FROM example_engagements WHERE account_id = {account_external_id}"}} />'
        )
        membership = OrganizationMembership.objects.get(user=self.editor, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_table",
            resource_id=str(table.id),
            access_level="none",
            organization_member=membership,
        )
        with patch("posthog.hogql.database.database._evaluate_warehouse_access_control_flag", return_value=True):
            response = self.client.post(self.endpoint, {"name": "SQL view", "content": content}, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not AccountView.objects.for_team(self.team.id).filter(name="SQL view").exists()

    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
            {"key": AvailableFeature.AUDIT_LOGS, "name": AvailableFeature.AUDIT_LOGS},
        ]
        self.organization.save()
        self.endpoint = f"/api/projects/{self.team.id}/account_views/"
        self.viewer = User.objects.create_and_join(self.organization, "viewer@example.com", "testtest")
        self.editor = User.objects.create_and_join(self.organization, "editor@example.com", "testtest")
        self.project_admin = User.objects.create_and_join(self.organization, "admin@example.com", "testtest")
        project_admin_membership = OrganizationMembership.objects.get(
            user=self.project_admin, organization=self.organization
        )
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            organization_member=project_admin_membership,
            access_level="admin",
        )
        self._set_access(self.viewer, "viewer")
        self._set_access(self.editor, "editor")
        self._set_access(self.project_admin, "viewer")

    def _set_access(self, user: User, access_level: str) -> None:
        membership = OrganizationMembership.objects.get(user=user, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="customer_analytics",
            access_level=access_level,
            organization_member=membership,
        )

    def _create(self, name: str = "Account workspace") -> dict:
        response = self.client.post(
            self.endpoint,
            {
                "name": name,
                "content": account_view_content('<Usage nodeId="usage-one" title="Product usage" />'),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertEqual(response.json()["visibility"], "private")
        return response.json()

    def _publish(self, view: dict) -> dict:
        response = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {"visibility": "team", "version": view["version"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        return response.json()

    @parameterized.expand(
        [
            ({"dataset": "ci", "mode": "count", "selectedSeries": ["build"]},),
            ({"source": None},),
            ({"source": {"kind": "product_usage"}},),
            ({"source": {"kind": "hogql", "query": "SELECT 1 AS r, 2 AS c", "mapping": {"row": "r", "column": "c"}}},),
        ]
    )
    def test_dot_matrix_config_roundtrips_and_rejects_invalid_updates(self, config: dict) -> None:
        content = account_view_content(f'<DotMatrix nodeId="matrix-one" config={{{json.dumps(config)}}} />')
        response = self.client.post(self.endpoint, {"name": "Dot matrix", "content": content}, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        view = response.json()
        self.assertEqual(self.client.get(f"{self.endpoint}{view['id']}/").json()["content"], content)
        invalid = account_view_content('<DotMatrix nodeId="matrix-one" config={{"dataset":"production"}} />')
        update = self.client.patch(
            f"{self.endpoint}{view['id']}/", {"version": view["version"], "content": invalid}, format="json"
        )
        self.assertEqual(update.status_code, status.HTTP_400_BAD_REQUEST, update.json())
        self.assertEqual(self.client.get(f"{self.endpoint}{view['id']}/").json()["content"], content)

    def test_properties_widgets_roundtrip_independent_ordered_selections_with_stale_references(self) -> None:
        first = {
            "properties": [
                {"kind": "account", "key": "website_domain"},
                {"kind": "custom_property", "id": "11111111-1111-4111-8111-111111111111"},
            ]
        }
        second = {
            "properties": [
                {"kind": "relationship", "id": "22222222-2222-4222-8222-222222222222"},
                {"kind": "account", "key": "known_emails"},
            ]
        }
        content = account_view_content(
            f'<Properties nodeId="properties-one" config={{{json.dumps(first)}}} />',
            '<Notes nodeId="notes-one" />',
            f'<Properties nodeId="properties-two" config={{{json.dumps(second)}}} />',
        )
        response = self.client.post(self.endpoint, {"name": "Account properties", "content": content}, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        view = response.json()
        self.assertEqual(view["content"], content)
        self.assertEqual(view["text_content"], "Properties\nNotes\nProperties")
        reloaded = self.client.get(f"{self.endpoint}{view['id']}/").json()
        self.assertEqual(reloaded["content"], content)
        updated_content = account_view_content(
            f'<Properties nodeId="properties-one" config={{{json.dumps(second)}}} />',
            f'<Properties nodeId="properties-two" config={{{json.dumps(first)}}} />',
        )
        updated = self.client.patch(
            f"{self.endpoint}{view['id']}/", {"version": view["version"], "content": updated_content}, format="json"
        )
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.json())
        self.assertEqual(updated.json()["content"], updated_content)
        self.assertEqual(self.client.get(f"{self.endpoint}{view['id']}/").json()["content"], updated_content)

    def test_private_view_is_not_visible_to_other_users(self) -> None:
        view = self._create()

        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(self.endpoint).json(), [])
        self.assertEqual(self.client.get(f"{self.endpoint}{view['id']}/").status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(
                f"{self.endpoint}{view['id']}/",
                {"name": "Changed", "version": view["version"]},
                format="json",
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_malformed_view_id_returns_not_found(self) -> None:
        malformed_id = "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz"
        self.assertEqual(self.client.get(f"{self.endpoint}{malformed_id}/").status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(f"{self.endpoint}{malformed_id}/", {"version": 1}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_team_view_is_visible_to_viewers_and_editable_by_editors(self) -> None:
        view = self._publish(self._create())

        self.client.force_login(self.viewer)
        listed = self.client.get(self.endpoint)
        self.assertEqual(listed.status_code, status.HTTP_200_OK, listed.json())
        self.assertEqual([item["id"] for item in listed.json()], [view["id"]])
        self.assertFalse(listed.json()[0]["can_edit"])
        self.assertFalse(listed.json()[0]["can_delete"])

        self.client.force_login(self.editor)
        updated = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {"name": "Renewal workspace", "version": view["version"]},
            format="json",
        )
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.json())
        self.assertEqual(updated.json()["name"], "Renewal workspace")
        self.assertTrue(updated.json()["can_edit"])
        self.assertFalse(updated.json()["can_delete"])

    def test_only_creator_or_project_admin_can_change_team_visibility_or_delete(self) -> None:
        view = self._publish(self._create())

        self.client.force_login(self.editor)
        denied_visibility = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {"visibility": "private", "version": view["version"]},
            format="json",
        )
        self.assertEqual(denied_visibility.status_code, status.HTTP_403_FORBIDDEN, denied_visibility.json())
        denied_delete = self.client.delete(f"{self.endpoint}{view['id']}/?version={view['version']}")
        self.assertEqual(denied_delete.status_code, status.HTTP_403_FORBIDDEN, denied_delete.json())

        self.client.force_login(self.user)
        deleted = self.client.delete(f"{self.endpoint}{view['id']}/?version={view['version']}")
        self.assertEqual(deleted.status_code, status.HTTP_204_NO_CONTENT)

    def test_project_admin_without_account_editor_can_only_change_team_view_visibility(self) -> None:
        view = self._publish(self._create())

        self.client.force_login(self.project_admin)
        listed = self.client.get(self.endpoint)
        self.assertEqual(listed.status_code, status.HTTP_200_OK, listed.json())
        self.assertFalse(listed.json()[0]["can_edit"])
        self.assertTrue(listed.json()[0]["can_change_visibility"])

        denied_name = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {"name": "Blocked edit", "version": view["version"]},
            format="json",
        )
        self.assertEqual(denied_name.status_code, status.HTTP_403_FORBIDDEN, denied_name.json())
        denied_content = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {
                "content": account_view_content('<Usage nodeId="blocked-usage" title="Blocked content" />'),
                "version": view["version"],
            },
            format="json",
        )
        self.assertEqual(denied_content.status_code, status.HTTP_403_FORBIDDEN, denied_content.json())

        made_private = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {"visibility": "private", "version": view["version"]},
            format="json",
        )
        self.assertEqual(made_private.status_code, status.HTTP_200_OK, made_private.json())
        self.assertEqual(made_private.json()["visibility"], "private")
        self.assertTrue(made_private.json()["can_delete"])

        deleted = self.client.delete(f"{self.endpoint}{view['id']}/?version={made_private.json()['version']}")
        self.assertEqual(deleted.status_code, status.HTTP_204_NO_CONTENT)

    def test_environment_only_admin_cannot_change_parent_project_views(self) -> None:
        view = self._publish(self._create())
        environment = Team.objects.create(organization=self.organization, parent_team=self.team, name="Environment")
        environment_admin = User.objects.create_and_join(self.organization, "environment-admin@example.com", "testtest")
        membership = OrganizationMembership.objects.get(user=environment_admin, organization=self.organization)
        AccessControl.objects.create(
            team=environment,
            resource="project",
            resource_id=str(environment.id),
            organization_member=membership,
            access_level="admin",
        )
        AccessControl.objects.create(
            team=environment,
            resource="customer_analytics",
            access_level="editor",
            organization_member=membership,
        )
        self._set_access(environment_admin, "viewer")
        environment_view_endpoint = f"/api/projects/{environment.id}/account_views/{view['id']}/"

        self.client.force_login(environment_admin)
        renamed = self.client.patch(
            environment_view_endpoint, {"name": "Renamed", "version": view["version"]}, format="json"
        )
        deleted = self.client.delete(f"{environment_view_endpoint}?version={view['version']}")

        self.assertEqual(renamed.status_code, status.HTTP_403_FORBIDDEN, renamed.json())
        self.assertEqual(deleted.status_code, status.HTTP_403_FORBIDDEN, deleted.json())
        preserved = AccountView.objects.for_team(self.team.id).get(id=view["id"])
        self.assertEqual(preserved.name, view["name"])
        self.assertIsNone(preserved.deleted_at)

    def test_account_specific_editor_cannot_edit_team_views_but_can_edit_own_private_views(self) -> None:
        team_view = self._publish(self._create())
        account_editor = User.objects.create_and_join(self.organization, "account-editor@example.com", "testtest")
        membership = OrganizationMembership.objects.get(user=account_editor, organization=self.organization)
        account = Account.objects.for_team(self.team.id).create(team=self.team, name="Restricted account")
        AccessControl.objects.create(
            team=self.team,
            resource="customer_analytics",
            access_level="none",
            organization_member=membership,
        )
        AccessControl.objects.create(
            team=self.team,
            resource="account",
            resource_id=str(account.id),
            access_level="editor",
            organization_member=membership,
        )
        private_view = AccountView.objects.for_team(self.team.id).create(
            team=self.team,
            name="Private workspace",
            content=account_view_content('<Usage nodeId="private-usage" />'),
            created_by=account_editor,
            last_modified_by=account_editor,
        )

        self.client.force_login(account_editor)
        denied = self.client.patch(
            f"{self.endpoint}{team_view['id']}/",
            {"name": "Blocked edit", "version": team_view["version"]},
            format="json",
        )
        self.assertEqual(denied.status_code, status.HTTP_403_FORBIDDEN, denied.json())
        self.assertEqual(AccountView.objects.for_team(self.team.id).get(id=team_view["id"]).name, "Account workspace")

        updated_private = self.client.patch(
            f"{self.endpoint}{private_view.id}/",
            {"name": "Updated private workspace", "version": private_view.version},
            format="json",
        )
        self.assertEqual(updated_private.status_code, status.HTTP_200_OK, updated_private.json())
        self.assertTrue(updated_private.json()["can_edit"])

    def test_dashboard_view_keeps_its_engine_and_validates_updates_against_it(self) -> None:
        created = self.client.post(
            self.endpoint,
            {"name": "Board", "engine": "dashboards-v2", "content": dashboard_view_content()},
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.json())
        self.assertEqual(created.json()["engine"], "dashboards-v2")
        self.assertEqual(created.json()["content"], dashboard_view_content())
        view = created.json()

        markdown = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {
                "engine": "markdown",
                "content": account_view_content('<Usage nodeId="usage-one" />'),
                "version": view["version"],
            },
            format="json",
        )
        self.assertEqual(markdown.status_code, status.HTTP_400_BAD_REQUEST, markdown.json())

        renamed = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {"engine": "markdown", "name": "Renamed", "version": view["version"]},
            format="json",
        )
        self.assertEqual(renamed.status_code, status.HTTP_200_OK, renamed.json())
        saved = AccountView.objects.for_team(self.team.id).get(id=view["id"])
        self.assertEqual((saved.engine, saved.content), ("dashboards-v2", dashboard_view_content()))

    def test_stale_update_returns_conflict_without_overwriting_newer_content(self) -> None:
        view = self._create()
        first = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {"name": "First save", "version": view["version"]},
            format="json",
        )
        self.assertEqual(first.status_code, status.HTTP_200_OK, first.json())
        unchanged = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {"version": first.json()["version"]},
            format="json",
        )
        self.assertEqual(unchanged.status_code, status.HTTP_200_OK, unchanged.json())
        self.assertEqual(unchanged.json()["version"], first.json()["version"])

        stale = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {"name": "Stale save", "version": view["version"]},
            format="json",
        )
        self.assertEqual(stale.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(AccountView.objects.for_team(self.team.id).get(id=view["id"]).name, "First save")

    @parameterized.expand(
        [
            ('<Usage nodeId="same" accountId="customer-1" />',),
            ('<Properties nodeId="properties" config={{"properties":[{"kind":"account","key":"name"}]}} />',),
        ]
    )
    def test_invalid_content_changes_no_state(self, component: str) -> None:
        response = self.client.post(
            self.endpoint,
            {
                "name": "Invalid",
                "content": account_view_content(component),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(AccountView.objects.for_team(self.team.id).exists())

    def test_deleting_creator_removes_private_views_and_preserves_team_views(self) -> None:
        private_view = self._create("Private workspace")
        team_view = self._publish(self._create("Shared workspace"))

        self.user.delete()

        self.assertFalse(AccountView.objects.unscoped().filter(id=private_view["id"]).exists())
        preserved = AccountView.objects.unscoped().get(id=team_view["id"])
        self.assertIsNone(preserved.created_by_id)

    def test_activity_log_masks_title_name_and_content_for_team_views(self) -> None:
        view = self._publish(self._create("Sensitive workspace"))
        updated = self.client.patch(
            f"{self.endpoint}{view['id']}/",
            {
                "name": "Updated workspace",
                "content": account_view_content('<Usage nodeId="usage-one" title="Renewal details" />'),
                "version": view["version"],
            },
            format="json",
        )
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.json())

        activities = ActivityLog.objects.filter(scope="AccountView", item_id=view["id"]).order_by("created_at")
        self.assertEqual([activity.activity for activity in activities], ["created", "updated", "updated"])
        for activity in activities:
            assert isinstance(activity.detail, dict)
            self.assertIsNone(activity.detail.get("name"))
            self.assertNotIn("Sensitive workspace", str(activity.detail))
            self.assertNotIn("Updated workspace", str(activity.detail))
            self.assertNotIn("Product usage", str(activity.detail))
            self.assertNotIn("Renewal details", str(activity.detail))

        for user in (self.user, self.viewer):
            self.client.force_login(user)
            feed = self.client.get(f"/api/projects/{self.team.id}/activity_log/?scope=AccountView")
            self.assertEqual(feed.status_code, status.HTTP_200_OK, feed.json())
            self.assertEqual(feed.json()["results"], [])
