from posthog.test.base import NonAtomicBaseTest, run_clickhouse_statement_in_parallel
from unittest.mock import patch

from parameterized import parameterized

from posthog.schema import CacheMissResponse, HogQLFilters, HogQLPropertyFilter, HogQLQuery

from posthog.hogql import ast
from posthog.hogql.database.schema.app_metrics2 import METALYTICS_APP_SOURCE
from posthog.hogql.errors import QueryError
from posthog.hogql.query import execute_hogql_query

from posthog.auth import ProjectSecretAPIKeyUser
from posthog.constants import AvailableFeature
from posthog.hogql_queries.access_controlled_resources import queried_access_controlled_resources
from posthog.hogql_queries.query_runner import ExecutionMode, get_query_runner
from posthog.models import OrganizationMembership, User
from posthog.models.app_metrics2.sql import TRUNCATE_APP_METRICS2_TABLE_SQL
from posthog.models.project_secret_api_key import ProjectSecretAPIKey
from posthog.test.fixtures import create_app_metric2

from products.access_control.backend.facade.testing import create_access_control
from products.access_control.backend.facade.user_access_control import WAREHOUSE_ACCESS_SCOPES
from products.dashboards.backend.facade.testing import create_dashboard
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_tools.backend.facade.models import DataWarehouseJoin
from products.product_analytics.backend.facade.models import Insight


def _view(team_id: int, instance_id: str, user_id: int, count: int = 1) -> None:
    create_app_metric2(
        team_id=team_id,
        app_source=METALYTICS_APP_SOURCE,
        app_source_id=str(user_id),
        instance_id=instance_id,
        metric_kind="",
        metric_name="viewed",
        count=count,
    )


# ClickHouse reads the system tables from Postgres over its own connection, which sees only committed rows.
class TestMetalytics(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self) -> None:
        super().setUp()
        run_clickhouse_statement_in_parallel([TRUNCATE_APP_METRICS2_TABLE_SQL])
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        self.other_user = User.objects.create_and_join(self.organization, "viewer@example.com", None)

        self.dashboards = {
            name: create_dashboard(team_id=self.team.pk, name=name, created_by_id=creator.pk)
            for name, creator in [("shared", self.other_user), ("secret", self.other_user), ("own", self.user)]
        }
        self.insights = {
            name: Insight.objects.create(team=self.team, name=name, created_by=self.other_user)
            for name in ("shared", "secret")
        }
        self.instance_ids = {
            **{f"dashboard {name}": f"Dashboard:{dashboard_id}" for name, dashboard_id in self.dashboards.items()},
            "insight shared": f"Insight:{self.insights['shared'].short_id}",
            "insight secret": f"Insight:{self.insights['secret'].id}",
            "insight secret by short id": f"Insight:{self.insights['secret'].short_id}",
            "recording": "Replay:0190-session",
            "replay observation": "ReplayObservation:0190a1b2-0000-7000-8000-000000000002",
            "cohort": "Cohort:7",
            # A shared metric's page records its views under the experiment type.
            "shared metric": "Experiment:987654",
            "unknown type": "Imaginary:1",
            "platform alert": "PlatformAlertConfiguration:0190a1b2-0000-7000-8000-000000000001",
        }
        for instance_id in self.instance_ids.values():
            _view(self.team.pk, instance_id, self.other_user.pk)
        _view(self.team.pk + 1000, f"Dashboard:{self.dashboards['shared']}", self.other_user.pk)
        create_app_metric2(team_id=self.team.pk, app_source="hog_function", instance_id="run-1")

    def _rule(self, resource: str, resource_id: str | None, access_level: str) -> None:
        create_access_control(
            team_id=self.team.pk,
            resource=resource,
            resource_id=resource_id,
            access_level=access_level,
            organization_member_id=self.organization_membership.id,
        )

    @parameterized.expand(
        [
            ("no rules", [], ["unknown type"]),
            (
                "objects denied",
                [
                    ("dashboard", "secret", "none"),
                    ("dashboard", "own", "none"),
                    ("insight", "secret", "none"),
                    ("experiment_saved_metric", "987654", "none"),
                ],
                # The creator keeps their own dashboard, as the dashboards API lets them.
                [
                    "dashboard secret",
                    "insight secret",
                    "insight secret by short id",
                    "shared metric",
                    "platform alert",
                    "unknown type",
                ],
            ),
            (
                "only granted objects",
                [("dashboard", None, "none"), ("dashboard", "shared", "viewer"), ("session_recording", None, "none")],
                ["dashboard secret", "recording", "replay observation", "unknown type"],
            ),
            ("no logs access", [("logs", None, "none")], ["platform alert", "unknown type"]),
            (
                "no dashboard access",
                [("dashboard", None, "none")],
                ["dashboard shared", "dashboard secret", "dashboard own", "unknown type"],
            ),
        ]
    )
    def test_metalytics_returns_only_views_of_objects_the_reader_may_view(
        self, _name: str, rules: list[tuple[str, str | None, str]], hidden: list[str]
    ) -> None:
        object_ids = {
            **{("dashboard", name): str(dashboard_id) for name, dashboard_id in self.dashboards.items()},
            **{("insight", name): str(insight.id) for name, insight in self.insights.items()},
            ("experiment_saved_metric", "987654"): "987654",
        }
        for resource, name, access_level in rules:
            self._rule(resource, object_ids[resource, name] if name else None, access_level)

        response = execute_hogql_query(
            "SELECT instance_id, user_id, views FROM system.metalytics", team=self.team, user=self.user
        )

        assert sorted(response.results) == sorted(
            (instance_id, self.other_user.pk, 1) for key, instance_id in self.instance_ids.items() if key not in hidden
        )

    @parameterized.expand(
        [
            ("readable dashboard", "dashboard shared", 1),
            ("denied dashboard", "dashboard secret", 0),
            ("readable insight by short id", "insight shared", 1),
            ("denied insight by short id", "insight secret by short id", 0),
        ]
    )
    def test_metalytics_for_one_object_follows_its_access(self, _name: str, key: str, expected_views: int) -> None:
        self._rule("dashboard", str(self.dashboards["secret"]), "none")
        self._rule("insight", str(self.insights["secret"].id), "none")

        response = execute_hogql_query(
            "SELECT sum(views) FROM system.metalytics WHERE instance_id = {instance_id}",
            team=self.team,
            user=self.user,
            placeholders={"instance_id": ast.Constant(value=self.instance_ids[key])},
        )

        assert response.results == [(expected_views,)]

    @parameterized.expand(
        [
            ("without the dashboard scope", ["query:read", "activity_log:read"], []),
            (
                "with the dashboard scope",
                ["query:read", "activity_log:read", "dashboard:read"],
                ["dashboard shared", "dashboard secret", "dashboard own"],
            ),
        ]
    )
    def test_metalytics_for_a_secret_key_follows_its_scopes(self, _name: str, scopes: list[str], visible: list[str]):
        key = ProjectSecretAPIKey.objects.create(
            team=self.team, label="metalytics", secure_value="sha256$" + "a" * 64, scopes=scopes
        )

        response = execute_hogql_query(
            "SELECT instance_id FROM system.metalytics", team=self.team, user=ProjectSecretAPIKeyUser(key)
        )

        assert sorted(row[0] for row in response.results) == sorted(self.instance_ids[key] for key in visible)

    @parameterized.expand([("with the audit logs plan", True), ("without the audit logs plan", False)])
    def test_metalytics_on_cloud_needs_the_audit_logs_plan(self, _name: str, entitled: bool) -> None:
        features = [AvailableFeature.ACCESS_CONTROL, *([AvailableFeature.AUDIT_LOGS] if entitled else [])]
        self.organization.available_product_features = [{"key": feature, "name": feature} for feature in features]
        self.organization.save()

        with patch("posthog.cloud_utils.is_cloud", return_value=True):
            if entitled:
                response = execute_hogql_query("SELECT count() FROM system.metalytics", team=self.team, user=self.user)
                assert response.results == [(len(self.instance_ids) - 1,)]
            else:
                with self.assertRaises(QueryError):
                    execute_hogql_query("SELECT count() FROM system.metalytics", team=self.team, user=self.user)

    @parameterized.expand(
        [
            ("app_metrics", "SELECT app_source, instance_id FROM app_metrics"),
            ("renamed columns", "SELECT source, instance_id FROM app_metrics AS m(source, app_source)"),
        ]
    )
    def test_app_metrics_leaves_out_the_metalytics_rows(self, _name: str, query: str) -> None:
        response = execute_hogql_query(query, team=self.team, user=self.user)

        assert response.results == [("hog_function", "run-1")]

    @parameterized.expand(
        [("a member", frozenset()), ("a principal that bypasses warehouse rules", WAREHOUSE_ACCESS_SCOPES)]
    )
    def test_metalytics_results_are_cached_per_object_access(self, _name: str, bypassed: frozenset[str]) -> None:
        resources = queried_access_controlled_resources(
            HogQLQuery(query="SELECT sum(views) FROM system.metalytics"), self.team, bypassed_scopes=bypassed
        )

        assert (
            resources is not None
            and {
                "activity_log",
                "dashboard",
                "experiment_saved_metric",
                "insight",
                "session_recording",
                "warehouse_view",
            }
            <= resources
        )

    @parameterized.expand(
        [
            ("reads app_metrics", "SELECT count() FROM app_metrics", True),
            ("reads a view of app_metrics", "SELECT count() FROM metrics_view", True),
            ("reads a view of that view", "SELECT count() FROM metrics_rollup", True),
            ("reads a view of events", "SELECT count() FROM events_view", False),
            ("reads another table", "SELECT count() FROM events", False),
        ]
    )
    def test_app_metrics_results_are_cached_under_the_hidden_sources(self, _name: str, query: str, expected: bool):
        for name, definition in [
            ("metrics_view", "SELECT app_source FROM app_metrics"),
            ("metrics_rollup", "SELECT count() FROM metrics_view"),
            ("events_view", "SELECT event FROM events"),
        ]:
            DataWarehouseSavedQuery.objects.create(
                team=self.team, name=name, query={"kind": "HogQLQuery", "query": definition}
            )

        payload = get_query_runner(HogQLQuery(query=query), team=self.team, user=self.user).get_cache_payload()

        assert ("app_metrics_hidden_sources" in payload) == expected

    @parameterized.expand(
        [
            ("reads system.metalytics", "SELECT count() FROM system.metalytics", True),
            ("reads a view of system.metalytics", "SELECT count() FROM views_view", True),
            ("reads system.metalytics by an escaped name", r"SELECT count() FROM system.`meta\0lytics`", True),
            ("joins a view of system.metalytics", "SELECT count() FROM joined_view", True),
            (
                "reads system.metalytics beside a CTE of that name",
                "SELECT count() FROM system.metalytics WHERE 1 IN (WITH `system.metalytics` AS (SELECT 1 AS x) "
                "SELECT x FROM `system.metalytics`)",
                True,
            ),
            ("reads another table", "SELECT count() FROM events", False),
            ("names metalytics in a string", "SELECT count() FROM events WHERE event = 'system.metalytics'", False),
            (
                "filters on a subquery of system.metalytics",
                "SELECT count() FROM events WHERE {filters}",
                True,
                "(SELECT count() FROM system.metalytics) > 0",
            ),
        ]
    )
    def test_metalytics_results_are_recomputed_and_keyed_on_the_plan(
        self, _name: str, query: str, expected: bool, filter_expression: str | None = None
    ):
        for name, definition in [
            ("views_view", "SELECT instance_id FROM system.metalytics"),
            ("joined_view", "SELECT event FROM events"),
        ]:
            DataWarehouseSavedQuery.objects.create(
                team=self.team, name=name, query={"kind": "HogQLQuery", "query": definition}
            )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="joined_view",
            source_table_key="event",
            joining_table_name="views_view",
            joining_table_key="instance_id",
            field_name="views",
        )
        filters = HogQLFilters(properties=[HogQLPropertyFilter(key=filter_expression)]) if filter_expression else None
        runner = get_query_runner(HogQLQuery(query=query, filters=filters), team=self.team, user=self.user)

        assert runner.requires_fresh_calculation() == expected
        assert ("audit_logs_available" in runner.get_cache_payload()) == expected

    def test_metalytics_results_are_not_served_from_the_cache_alone(self) -> None:
        query = HogQLQuery(query="SELECT count() FROM system.metalytics")
        get_query_runner(query, team=self.team, user=self.user).run(
            execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, user=self.user
        )

        response = get_query_runner(query, team=self.team, user=self.user).run(
            execution_mode=ExecutionMode.CACHE_ONLY_NEVER_CALCULATE, user=self.user
        )

        assert isinstance(response, CacheMissResponse)
