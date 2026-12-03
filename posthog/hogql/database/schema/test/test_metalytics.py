from posthog.test.base import NonAtomicBaseTest, run_clickhouse_statement_in_parallel

from parameterized import parameterized

from posthog.schema import HogQLQuery

from posthog.hogql.database.schema.app_metrics2 import METALYTICS_APP_SOURCE
from posthog.hogql.query import execute_hogql_query

from posthog.constants import AvailableFeature
from posthog.hogql_queries.access_controlled_resources import queried_access_controlled_resources
from posthog.models import OrganizationMembership, User
from posthog.models.app_metrics2.sql import TRUNCATE_APP_METRICS2_TABLE_SQL
from posthog.test.fixtures import create_app_metric2

from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.models.dashboard import Dashboard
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
            name: Dashboard.objects.create(team=self.team, name=name, created_by=creator)
            for name, creator in [("shared", self.other_user), ("secret", self.other_user), ("own", self.user)]
        }
        self.insights = {
            name: Insight.objects.create(team=self.team, name=name, created_by=self.other_user)
            for name in ("shared", "secret")
        }
        self.instance_ids = {
            **{f"dashboard {name}": f"Dashboard:{dashboard.id}" for name, dashboard in self.dashboards.items()},
            "insight shared": f"Insight:{self.insights['shared'].short_id}",
            "insight secret": f"Insight:{self.insights['secret'].id}",
            "insight secret by short id": f"Insight:{self.insights['secret'].short_id}",
            "recording": "Replay:0190-session",
            "cohort": "Cohort:7",
        }
        for instance_id in self.instance_ids.values():
            _view(self.team.pk, instance_id, self.other_user.pk)
        _view(self.team.pk + 1000, f"Dashboard:{self.dashboards['shared'].id}", self.other_user.pk)
        create_app_metric2(team_id=self.team.pk, app_source="hog_function", instance_id="run-1")

    def _rule(self, resource: str, resource_id: str | None, access_level: str) -> None:
        AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=resource_id,
            access_level=access_level,
            organization_member=self.organization_membership,
        )

    @parameterized.expand(
        [
            ("no rules", [], []),
            (
                "objects denied",
                [("dashboard", "secret", "none"), ("dashboard", "own", "none"), ("insight", "secret", "none")],
                # The creator keeps their own dashboard, as the dashboards API lets them.
                ["dashboard secret", "insight secret", "insight secret by short id"],
            ),
            (
                "only granted objects",
                [("dashboard", None, "none"), ("dashboard", "shared", "viewer"), ("session_recording", None, "none")],
                ["dashboard secret", "recording"],
            ),
            (
                "no dashboard access",
                [("dashboard", None, "none")],
                ["dashboard shared", "dashboard secret", "dashboard own"],
            ),
        ]
    )
    def test_metalytics_returns_only_views_of_objects_the_reader_may_view(
        self, _name: str, rules: list[tuple[str, str | None, str]], hidden: list[str]
    ) -> None:
        object_ids = {
            **{("dashboard", name): dashboard.id for name, dashboard in self.dashboards.items()},
            **{("insight", name): insight.id for name, insight in self.insights.items()},
        }
        for resource, name, access_level in rules:
            self._rule(resource, str(object_ids[resource, name]) if name else None, access_level)

        response = execute_hogql_query(
            "SELECT instance_id, user_id, views FROM system.metalytics", team=self.team, user=self.user
        )

        assert sorted(response.results) == sorted(
            (instance_id, self.other_user.pk, 1) for key, instance_id in self.instance_ids.items() if key not in hidden
        )

    @parameterized.expand(
        [
            ("app_metrics", "SELECT app_source, instance_id FROM app_metrics"),
            ("renamed columns", "SELECT source, instance_id FROM app_metrics AS m(source, app_source)"),
        ]
    )
    def test_app_metrics_leaves_out_the_metalytics_rows(self, _name: str, query: str) -> None:
        response = execute_hogql_query(query, team=self.team, user=self.user)

        assert response.results == [("hog_function", "run-1")]

    def test_metalytics_results_are_cached_per_object_access(self) -> None:
        resources = queried_access_controlled_resources(
            HogQLQuery(query="SELECT sum(views) FROM system.metalytics"), self.team
        )

        assert resources is not None and {"activity_log", "dashboard", "insight", "session_recording"} <= resources
