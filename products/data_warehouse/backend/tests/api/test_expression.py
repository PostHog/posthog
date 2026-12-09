from types import SimpleNamespace
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized
from rest_framework.exceptions import ValidationError as DRFValidationError

from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import ExpressionField
from posthog.hogql.errors import QueryError
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.test.utils import json_dynamic_read_sql

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.instance_setting import override_instance_config
from posthog.models.scoping import team_scope

from products.actions.backend.facade.testing import create_action
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_tools.backend.facade.models import DataWarehouseJoin
from products.data_tools.backend.models.expression import DataWarehouseExpression
from products.data_warehouse.backend.presentation.views.expression import (
    MAX_EXPRESSION_LENGTH,
    DataWarehouseExpressionSerializer,
)
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource


class TestExpressionApi(APIBaseTest):
    def _create(self, table_name="events", field_name="browser", expression="properties.$browser"):
        return self.client.post(
            f"/api/environments/{self.team.id}/warehouse_expressions/",
            {"table_name": table_name, "field_name": field_name, "expression": expression},
        )

    def _database(self) -> Database:
        return Database.create_for(team_id=self.team.pk, user=self.user)

    def test_create_injects_field_usable_in_queries(self):
        response = self._create()
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual(data["table_name"], "events")
        self.assertEqual(data["field_name"], "browser")
        self.assertEqual(data["expression"], "properties.$browser")

        database = self._database()
        field = database.get_table("events").fields.get("browser")
        self.assertIsInstance(field, ExpressionField)

        context = HogQLContext(team_id=self.team.pk, database=database, enable_select_queries=True)
        printed, _ = prepare_and_print_ast(parse_select("SELECT browser FROM events"), context, "clickhouse")
        if context.uses_new_events_schema():
            self.assertIn(f"{json_dynamic_read_sql('events.properties', ['$browser'])} AS browser", printed)
        else:
            self.assertIn("JSONExtractRaw(events.properties", printed)
            self.assertIn("$browser", context.values.values())

    @parameterized.expand(
        [
            ("override_existing_field", "events", "event", "properties.$browser"),
            ("field_name_with_period", "events", "my.field", "properties.$browser"),
            # "*" resolves as a wildcard, so if it were saved it would smuggle a bare star
            # into every teammate's SELECT * and expose hidden physical columns.
            ("field_name_star", "events", "*", "properties.$browser"),
            ("field_name_with_backtick", "events", "bro`wser", "properties.$browser"),
            ("unknown_table", "not_a_table", "browser", "properties.$browser"),
            ("syntax_error", "events", "browser", "properties.$browser +"),
            ("unknown_column", "events", "browser", "upper(nonexistent_column)"),
            ("empty_expression", "events", "browser", ""),
            ("expression_too_long", "events", "browser", "1 + " + "1" * MAX_EXPRESSION_LENGTH),
        ]
    )
    def test_invalid_input_rejected(self, _name, table_name, field_name, expression):
        response = self._create(table_name=table_name, field_name=field_name, expression=expression)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(DataWarehouseExpression.objects.for_team(self.team.pk).count(), 0)

    @parameterized.expand(
        [
            ("equals", "event = '$feature_flag_called'"),
            ("in_list", "event IN ('$pageview', '$feature_flag_called')"),
            ("not_equals", "event != '$feature_flag_called'"),
            ("has", "has(['$feature_flag_called'], event)"),
            ("subquery", "(SELECT count() FROM events WHERE event = '$feature_flag_called')"),
            ("through_an_unfiltered_view", "(SELECT count() FROM event_names WHERE event = '$feature_flag_called')"),
            (
                "through_a_view_that_only_labels_flag_calls",
                "(SELECT count() FROM labeled_event_names WHERE event = '$feature_flag_called')",
            ),
            ("through_another_field", "event_name = '$feature_flag_called'"),
            ("through_a_join_to_an_unfiltered_view", "related.event = '$feature_flag_called'"),
            ("through_a_join_to_a_view_that_renames_event", "renamed.name = '$feature_flag_called'"),
            ("through_a_second_join", "renamed.kind.category = 'flag call' AND '$feature_flag_called' != ''"),
            (
                "through_a_column_alias",
                "(SELECT count() FROM events AS e(u, name) WHERE e.name = '$feature_flag_called')",
            ),
            ("action", None),
        ]
    )
    def test_expression_selecting_flag_calls_rejected(self, _name: str, expression: str | None) -> None:
        self._read_flag_calls_only_from_flag_evaluations()
        self.assertEqual(self._create(field_name="event_name", expression="event").status_code, 201)
        self._saved_view("event_names", "SELECT distinct_id, event FROM events", ["distinct_id", "event"])
        self._saved_view(
            "renamed_event_names", "SELECT distinct_id, event AS name FROM events", ["distinct_id", "name"]
        )
        self._join_events_to("event_names", "related")
        self._join_events_to("renamed_event_names", "renamed")
        self._saved_view(
            "kinds", "SELECT '$feature_flag_called' AS name, 'flag call' AS category", ["name", "category"]
        )
        self._join_events_to("kinds", "kind", source_table="renamed_event_names", key="name")
        self._saved_view(
            "labeled_event_names",
            "SELECT event, '$feature_flag_called' AS flag_name FROM events",
            ["event", "flag_name"],
        )
        if expression is None:
            action = create_action(team=self.team, name="flag calls", steps_json=[{"event": "$feature_flag_called"}])
            expression = f"matchesAction({action.id})"

        response = self._create(field_name="is_flag_call", expression=expression)

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("posthog.flag_evaluations", response.json()["detail"])

    def test_expression_that_reads_flag_calls_can_be_soft_deleted_once_they_leave_events(self) -> None:
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization,
            defaults={"flag_evaluations_mode": FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY},
        )
        expression = DataWarehouseExpression.objects.for_team(self.team.pk).create(
            team=self.team, table_name="events", field_name="is_flag_call", expression="event = '$feature_flag_called'"
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_expressions/{expression.id}/", {"deleted": True}
        )

        self.assertEqual(response.status_code, 200, response.content)

        restore = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_expressions/{expression.id}/", {"deleted": False}
        )

        self.assertEqual(restore.status_code, 400, restore.content)

    @parameterized.expand(
        [
            ("through_a_saved_view", "(SELECT n FROM calls)"),
            ("without_reading_event", "properties.$feature_flag = '$feature_flag_called'"),
            ("through_a_join_to_a_view_of_flag_calls", "flag_calls.event = '$feature_flag_called'"),
        ]
    )
    def test_expression_naming_flag_calls_allowed(self, _name: str, expression: str) -> None:
        self._read_flag_calls_only_from_flag_evaluations()
        self._saved_view("calls", "SELECT count() AS n FROM events WHERE event = '$feature_flag_called'", ["n"])
        self._saved_view(
            "flag_call_names",
            "SELECT distinct_id, event FROM events WHERE event = '$feature_flag_called'",
            ["distinct_id", "event"],
        )
        self._join_events_to("flag_call_names", "flag_calls")

        response = self._create(field_name="flag_call_value", expression=expression)

        self.assertEqual(response.status_code, 201, response.content)

    @parameterized.expand(
        [
            ("rewritten_view", False, "(SELECT n FROM activity_count)", 201),
            ("unrewritten_view", True, "(SELECT n FROM activity_count)", 400),
            ("also_reads_events", False, "(SELECT n FROM activity_count) > 0 AND event = '$feature_flag_called'", 400),
        ]
    )
    def test_expression_reading_mixed_event_view(
        self, _name: str, union_disabled: bool, expression: str, expected_status: int
    ) -> None:
        self._read_flag_calls_only_from_flag_evaluations()
        self._saved_view(
            "activity_count",
            "SELECT count() AS n FROM events WHERE event IN ('$pageview', '$feature_flag_called')",
            ["n"],
        )
        with override_instance_config("FLAG_EVALUATIONS_UNION_DISABLED", union_disabled):
            response = self._create(field_name="activity", expression=expression)

        self.assertEqual(response.status_code, expected_status, response.content)
        if expected_status == 400:
            self.assertIn("posthog.flag_evaluations", response.json()["detail"])

    def test_expression_reading_flag_calls_through_a_saved_view_rejected_while_events_holds_them(self) -> None:
        self._saved_view("calls", "SELECT count() AS n FROM events WHERE event = '$feature_flag_called'", ["n"])

        response = self._create(field_name="flag_call_value", expression="(SELECT n FROM calls)")

        self.assertEqual(response.status_code, 400, response.content)

    def _read_flag_calls_only_from_flag_evaluations(self) -> None:
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization,
            defaults={"flag_evaluations_mode": FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY},
        )
        self.enterContext(
            patch("products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled", return_value=True)
        )

    def _join_events_to(
        self, view: str, field_name: str, source_table: str = "events", key: str = "distinct_id"
    ) -> None:
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name=source_table,
            source_table_key=key,
            joining_table_name=view,
            joining_table_key=key,
            field_name=field_name,
        )

    def _saved_view(self, name: str, query: str, columns: list[str]) -> None:
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=name,
            query={"kind": "HogQLQuery", "query": query},
            columns=dict.fromkeys(columns, {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}),
            created_by=self.user,
        )

    def test_expression_reading_event_through_a_join_to_another_table_allowed(self) -> None:
        DataWarehouseTable.objects.create(
            team=self.team,
            name="remote_calls",
            format="Parquet",
            url_pattern="https://bucket.s3.amazonaws.com/remote_calls/*.parquet",
            columns={
                "login": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True},
                "event": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True},
            },
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="properties.login",
            joining_table_name="remote_calls",
            joining_table_key="login",
            field_name="remote_calls",
        )

        response = self._create(table_name="persons", field_name="remote_event", expression="remote_calls.event")

        self.assertEqual(response.status_code, 201, response.content)

    def _view(self, name: str, *, materialized: bool = False, deleted: bool = False) -> DataWarehouseSavedQuery:
        columns = {"one": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}}
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=name,
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS one"},
            columns=columns,
            created_by=self.user,
            is_materialized=materialized,
            deleted=deleted,
        )
        if materialized:
            view.table = DataWarehouseTable.objects.create(
                team=self.team,
                name=name,
                format="Delta",
                # The catalog hides a view's own backing table by matching the view's folder path,
                # so the name resolves through the view rather than through this row.
                url_pattern=f"https://bucket.s3.amazonaws.com/{view.folder_path}/{name}",
                columns=columns,
            )
            view.save()
        return view

    def _table(self, name: str) -> DataWarehouseTable:
        return DataWarehouseTable.objects.create(
            team=self.team,
            name=name,
            format="Parquet",
            url_pattern=f"https://bucket.s3.amazonaws.com/{name}/*.parquet",
            columns={"one": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True}},
        )

    @parameterized.expand([("virtual", False), ("materialized", True)])
    def test_expression_on_a_view_rejected(self, _name: str, materialized: bool) -> None:
        self._view("orders", materialized=materialized)

        response = self._create(table_name="orders", field_name="derived", expression="one + 1")

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("is a view", response.json()["detail"])
        self.assertEqual(DataWarehouseExpression.objects.for_team(self.team.pk).count(), 0)

    @parameterized.expand([("view_is_deleted", True), ("table_shadows_the_view_name", False)])
    def test_expression_on_a_table_sharing_a_views_name_allowed(self, _name: str, deleted: bool) -> None:
        # A saved query may share its name with a warehouse table, and the catalog resolves that
        # name to the table. The expression lands on the table, so the view rule must not block it.
        self._table("orders")
        self._view("orders", deleted=deleted)

        response = self._create(table_name="orders", field_name="derived", expression="one + 1")

        self.assertEqual(response.status_code, 201, response.content)

    def test_per_team_count_cap(self):
        with patch(
            "products.data_warehouse.backend.presentation.views.expression.MAX_EXPRESSIONS_PER_TEAM",
            1,
        ):
            self.assertEqual(self._create().status_code, 201)
            response = self._create(field_name="os", expression="properties.$os")
            self.assertEqual(response.status_code, 400, response.content)

            # Soft-deleted rows don't count toward the cap on create, and restoring one
            # past the cap must be blocked too - otherwise create-deleted-then-restore
            # bypasses the limit entirely.
            deleted_response = self.client.post(
                f"/api/environments/{self.team.id}/warehouse_expressions/",
                {"table_name": "events", "field_name": "os", "expression": "properties.$os", "deleted": True},
            )
            self.assertEqual(deleted_response.status_code, 201, deleted_response.content)
            restore_url = f"/api/environments/{self.team.id}/warehouse_expressions/{deleted_response.json()['id']}/"
            self.assertEqual(self.client.patch(restore_url, {"deleted": False}).status_code, 400)

            # Restoring is fine once the team is back under the cap.
            active_id = DataWarehouseExpression.objects.for_team(self.team.pk).get(deleted=False).id
            self.client.delete(f"/api/environments/{self.team.id}/warehouse_expressions/{active_id}/")
            self.assertEqual(self.client.patch(restore_url, {"deleted": False}).status_code, 200)

    def test_mutually_recursive_expressions_fail_as_query_error(self):
        # Bypasses API validation the way a concurrent-save race would: each expression was
        # validated against a database that didn't yet contain the other.
        with team_scope(self.team.pk):
            DataWarehouseExpression.objects.create(
                team=self.team, table_name="events", field_name="field_a", expression="field_b"
            )
            DataWarehouseExpression.objects.create(
                team=self.team, table_name="events", field_name="field_b", expression="field_a"
            )

        context = HogQLContext(team_id=self.team.pk, database=self._database(), enable_select_queries=True)
        with self.assertRaises(QueryError):
            prepare_and_print_ast(parse_select("SELECT field_a FROM events"), context, "clickhouse")

    def test_duplicate_field_name_rejected(self):
        self.assertEqual(self._create().status_code, 201)
        response = self._create(expression="properties.$os")
        self.assertEqual(response.status_code, 400, response.content)

    def test_losing_duplicate_race_surfaces_as_validation_error(self):
        self.assertEqual(self._create().status_code, 201)

        # Calling create() directly skips validate()'s duplicate check, like a request that
        # passed validation concurrently and lost the race to the unique constraint.
        serializer = DataWarehouseExpressionSerializer(
            context={"team_id": self.team.pk, "request": SimpleNamespace(user=self.user)}
        )
        with team_scope(self.team.pk), self.assertRaises(DRFValidationError):
            serializer.create({"table_name": "events", "field_name": "browser", "expression": "1"})

    def test_update_changes_expression_and_rejects_self_reference(self):
        expression_id = self._create().json()["id"]

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_expressions/{expression_id}/",
            {"expression": "upper(properties.$os)"},
        )
        self.assertEqual(response.status_code, 200, response.content)

        database = self._database()
        field = database.get_table("events").fields["browser"]
        assert isinstance(field, ExpressionField)
        self.assertEqual(field.expr.to_hogql(), "upper(properties.$os)")

        response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_expressions/{expression_id}/",
            {"expression": "upper(browser)"},
        )
        self.assertEqual(response.status_code, 400, response.content)

    def test_soft_delete_removes_field(self):
        expression_id = self._create().json()["id"]

        response = self.client.delete(f"/api/environments/{self.team.id}/warehouse_expressions/{expression_id}/")
        self.assertEqual(response.status_code, 204, response.content)

        self.assertNotIn("browser", self._database().get_table("events").fields)
        self.assertEqual(
            self.client.get(f"/api/environments/{self.team.id}/warehouse_expressions/").json()["results"], []
        )
        expression = DataWarehouseExpression.objects.for_team(self.team.pk).get(id=expression_id)
        self.assertTrue(expression.deleted)

    def test_activity_log_records_who_did_what(self):
        expression_id = self._create().json()["id"]
        self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_expressions/{expression_id}/",
            {"expression": "upper(properties.$os)"},
        )
        self.client.delete(f"/api/environments/{self.team.id}/warehouse_expressions/{expression_id}/")

        logs = list(
            ActivityLog.objects.filter(team_id=self.team.pk, scope="DataWarehouseExpression", item_id=expression_id)
            .order_by("created_at")
            .values_list("activity", "user__email", "detail__name")
        )
        self.assertEqual(
            logs,
            [
                ("created", self.user.email, "events.browser"),
                ("updated", self.user.email, "events.browser"),
                ("deleted", self.user.email, "events.browser"),
            ],
        )

    @parameterized.expand(
        [
            (
                "postgres",
                "Postgres",
                {
                    "host": "localhost",
                    "port": 5432,
                    "database": "postgres",
                    "user": "postgres",
                    "password": "postgres",
                    "schema": "public",
                },
            ),
            (
                "clickhouse",
                "ClickHouse",
                {
                    "host": "localhost",
                    "port": 8443,
                    "database": "posthog",
                    "user": "default",
                    "password": "password",
                },
            ),
            ("managed_trino", "Postgres", {}),
        ]
    )
    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_connection_scoped_expression_saves_in_source_dialect(
        self, _name: str, source_type: str, job_inputs: dict[str, object], _flag: MagicMock
    ) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id=str(uuid4()),
            connection_id=str(uuid4()),
            status=ExternalDataSource.Status.COMPLETED,
            source_type=source_type,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="direct",
            job_inputs=job_inputs,
        )
        if _name == "managed_trino":
            source.prefix = "managed_warehouse"
            source.direct_query_enabled = True
            source.connection_metadata = {
                "engine": "duckdb",
                "system_managed": True,
                "credential_kind": "duckgres_service",
                "lifecycle_generation": 1,
            }
            source.save(update_fields=["prefix", "direct_query_enabled", "connection_metadata"])
        DataWarehouseTable.objects.create(
            name="events",
            format="Parquet",
            team=self.team,
            external_data_source=source,
            url_pattern="direct://trino" if _name == "managed_trino" else "",
            options={
                "direct_trino_catalog": "example",
                "direct_trino_schema": "public",
                "direct_trino_table": "events",
            },
            columns={
                "id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True},
                "team_id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "valid": True},
            },
        )

        create_response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_expressions/",
            {
                "table_name": "events",
                "field_name": "scoped_field",
                "expression": "id + 1",
                "connection_id": str(source.id),
            },
        )
        self.assertEqual(create_response.status_code, 201, create_response.content)

        expression_id = create_response.json()["id"]
        update_response = self.client.patch(
            f"/api/environments/{self.team.id}/warehouse_expressions/{expression_id}/",
            {"expression": "id + 2"},
        )
        self.assertEqual(update_response.status_code, 200, update_response.content)
        self.assertEqual(update_response.json()["expression"], "id + 2")

        direct_database = Database.create_for(
            team=self.team,
            user=self.user,
            connection_id=str(source.id),
        )
        field = direct_database.get_table("events").fields["scoped_field"]
        assert isinstance(field, ExpressionField)
        self.assertNotIn("scoped_field", self._database().get_table("events").fields)

    def test_stale_expression_degrades_instead_of_breaking_schema(self):
        # Bypasses API validation the way a valid expression goes stale in real life: the
        # referenced column exists at save time and disappears later.
        with team_scope(self.team.pk):
            DataWarehouseExpression.objects.create(
                team=self.team, table_name="events", field_name="broken", expression="upper(gone_column)"
            )

        database = self._database()
        self.assertIsInstance(database.get_table("events").fields.get("broken"), ExpressionField)

        context = HogQLContext(team_id=self.team.pk, database=database)
        serialized = database.serialize(context)
        self.assertIn("broken", serialized["events"].fields)
