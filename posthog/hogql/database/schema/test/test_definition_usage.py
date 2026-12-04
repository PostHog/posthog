from datetime import UTC, datetime

from posthog.test.base import BaseTest, NonAtomicBaseTest, run_clickhouse_statement_in_parallel

from parameterized import parameterized

from posthog.schema import HogQLQuery

from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import QueryError
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.query import execute_hogql_query

from posthog.auth import ProjectSecretAPIKeyUser
from posthog.constants import AvailableFeature
from posthog.hogql_queries.access_controlled_resources import queried_access_controlled_resources
from posthog.hogql_queries.utils.event_usage import (
    EVENT_USAGE_APP_SOURCE,
    PROPERTY_USAGE_APP_SOURCE,
    event_usage_instance_id,
    property_usage_instance_id,
)
from posthog.models.app_metrics2.sql import TRUNCATE_APP_METRICS2_TABLE_SQL
from posthog.models.project_secret_api_key import ProjectSecretAPIKey
from posthog.test.fixtures import create_app_metric2

from products.access_control.backend.facade.contracts import PropertyAccessLevel
from products.access_control.backend.facade.testing import create_property_access_control
from products.event_definitions.backend.facade.enums import PropertyDefinitionType
from products.event_definitions.backend.facade.testing import create_property_definition

QUERIED_AT = datetime(2026, 1, 2, 3, 45, tzinfo=UTC)
QUERIED_HOUR = datetime(2026, 1, 2, 3, 0, tzinfo=UTC)


def _log_usage(
    team_id: int,
    app_source: str,
    instance_id: str,
    *,
    user: str = "anonymous",
    source: str = "",
    count: int = 1,
    at: datetime = QUERIED_AT,
) -> None:
    create_app_metric2(
        team_id=team_id,
        app_source=app_source,
        app_source_id=user,
        instance_id=instance_id,
        metric_kind=source,
        metric_name="viewed",
        count=count,
        timestamp=at,
    )


class TestDefinitionUsageTables(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        run_clickhouse_statement_in_parallel([TRUNCATE_APP_METRICS2_TABLE_SQL])

    def test_event_usage_reads_the_event_rows_of_the_team(self) -> None:
        signed_up = event_usage_instance_id("signed_up")
        _log_usage(self.team.pk, EVENT_USAGE_APP_SOURCE, signed_up, user=str(self.user.pk), source="web", count=3)
        _log_usage(self.team.pk, EVENT_USAGE_APP_SOURCE, signed_up, source="alert", count=2)
        _log_usage(self.team.pk, EVENT_USAGE_APP_SOURCE, event_usage_instance_id("order:paid"), count=1)
        _log_usage(self.team.pk + 1000, EVENT_USAGE_APP_SOURCE, signed_up, count=99)
        _log_usage(self.team.pk, PROPERTY_USAGE_APP_SOURCE, "property:event:plan", count=4)
        # Other features write to the same table under their own source, and nothing stops one from reusing an id.
        _log_usage(self.team.pk, "hog_function", signed_up, count=7)

        response = execute_hogql_query(
            "SELECT name, timestamp, user_id, source, queries FROM system.event_definition_usage ORDER BY queries",
            team=self.team,
            user=self.user,
        )

        assert response.results == [
            ("order:paid", QUERIED_HOUR, None, "", 1),
            ("signed_up", QUERIED_HOUR, None, "alert", 2),
            ("signed_up", QUERIED_HOUR, self.user.pk, "web", 3),
        ]

    def test_property_usage_reads_every_shape_of_id_the_logger_writes(self) -> None:
        properties: list[tuple[str, str, int | None]] = [
            ("plan", "event", None),
            ("utm:source", "event", None),
            ("email", "person", None),
            ("$session_duration", "session", None),
            ("tier", "group", 0),
            ("seg:ment", "group", 3),
        ]
        for name, property_type, group_type_index in properties:
            _log_usage(
                self.team.pk,
                PROPERTY_USAGE_APP_SOURCE,
                property_usage_instance_id(property_type, name, group_type_index),
            )
        _log_usage(self.team.pk + 1000, PROPERTY_USAGE_APP_SOURCE, "property:event:theirs")
        _log_usage(self.team.pk, EVENT_USAGE_APP_SOURCE, event_usage_instance_id("signed_up"))

        response = execute_hogql_query(
            "SELECT name, type, group_type_index FROM system.property_definition_usage",
            team=self.team,
            user=self.user,
        )

        assert sorted(response.results, key=str) == sorted(properties, key=str)

    @parameterized.expand(
        [
            ("app_metrics", "SELECT app_source, instance_id, count FROM app_metrics"),
            ("posthog.app_metrics", "SELECT app_source, instance_id, count FROM posthog.app_metrics"),
            (
                "renamed columns",
                "SELECT source, instance_id, count FROM app_metrics AS m(source, app_source)",
            ),
        ]
    )
    def test_app_metrics_leaves_out_the_usage_rows(self, _name: str, query: str) -> None:
        _log_usage(self.team.pk, EVENT_USAGE_APP_SOURCE, event_usage_instance_id("signed_up"), count=3)
        _log_usage(self.team.pk, PROPERTY_USAGE_APP_SOURCE, property_usage_instance_id("event", "plan"), count=4)
        _log_usage(self.team.pk, "hog_function", "run-1", count=7)

        response = execute_hogql_query(query, team=self.team, user=self.user)

        assert response.results == [("hog_function", "run-1", 7)]

    def test_property_usage_hides_restricted_properties(self) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        for name, prop_type, group_type_index, restricted in [
            ("plan", PropertyDefinitionType.EVENT, None, True),
            ("plan", PropertyDefinitionType.PERSON, None, False),
            ("tier", PropertyDefinitionType.GROUP, 1, True),
            ("tier", PropertyDefinitionType.GROUP, 0, False),
        ]:
            definition = create_property_definition(
                team_id=self.team.pk,
                project_id=self.team.project_id,
                name=name,
                type=prop_type,
                group_type_index=group_type_index,
            )
            if restricted:
                create_property_access_control(
                    team_id=self.team.pk,
                    property_definition_id=definition.id,
                    access_level=PropertyAccessLevel.NONE.value,
                )
            _log_usage(
                self.team.pk,
                PROPERTY_USAGE_APP_SOURCE,
                property_usage_instance_id(prop_type.label.lower(), name, group_type_index),
            )

        response = execute_hogql_query(
            "SELECT name, type, group_type_index FROM system.property_definition_usage",
            team=self.team,
            user=self.user,
        )

        assert sorted(response.results, key=str) == [("plan", "person", None), ("tier", "group", 0)]

    @parameterized.expand(
        [
            ("event_definition_usage", EVENT_USAGE_APP_SOURCE, event_usage_instance_id("signed_up")),
            ("property_definition_usage", PROPERTY_USAGE_APP_SOURCE, property_usage_instance_id("event", "plan")),
        ]
    )
    def test_usage_hours_are_the_utc_hours_the_rows_are_stored_by(
        self, table_name: str, app_source: str, instance_id: str
    ) -> None:
        # 03:15 and 03:45 UTC are 08:45 and 09:15 in Kolkata: one stored hour, two local hours.
        self.team.timezone = "Asia/Kolkata"
        self.team.save()
        _log_usage(self.team.pk, app_source, instance_id, count=2, at=datetime(2026, 1, 2, 3, 15, tzinfo=UTC))
        _log_usage(self.team.pk, app_source, instance_id, count=3, at=QUERIED_AT)

        response = execute_hogql_query(
            f"SELECT timestamp, toString(timestamp), sum(queries) FROM system.{table_name} GROUP BY timestamp",
            team=self.team,
            user=self.user,
        )

        assert response.results == [(QUERIED_HOUR, "2026-01-02 08:30:00", 5)]

    @parameterized.expand(
        [
            ("event_definition_usage", "event_definition"),
            ("property_definition_usage", "property_definition"),
        ]
    )
    def test_usage_tables_need_the_scope_of_their_definitions(self, table_name: str, scope: str) -> None:
        psak = ProjectSecretAPIKey.objects.create(
            team=self.team, label=table_name, secure_value="sha256$" + "f" * 64, scopes=["insight:read"]
        )
        sql = f"SELECT sum(queries) FROM system.{table_name}"
        denied_context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=Database.create_for(team=self.team, user=ProjectSecretAPIKeyUser(psak)),
        )
        with self.assertRaises(QueryError):
            prepare_and_print_ast(parse_select(sql), denied_context, dialect="clickhouse")

        psak.scopes = [f"{scope}:read"]
        psak.save()
        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=Database.create_for(team=self.team, user=ProjectSecretAPIKeyUser(psak)),
        )
        prepare_and_print_ast(parse_select(sql), context, dialect="clickhouse")

        # The cache key partitions on the scope, so a reader without it is never served a cached answer.
        assert scope in (queried_access_controlled_resources(HogQLQuery(query=sql), self.team) or set())


class TestDefinitionUsageJoinsToDefinitions(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self) -> None:
        super().setUp()
        run_clickhouse_statement_in_parallel([TRUNCATE_APP_METRICS2_TABLE_SQL])

    def test_property_usage_joins_to_property_definitions_with_and_without_a_group_index(self) -> None:
        for name, prop_type, group_type_index, queries in [
            ("plan", PropertyDefinitionType.EVENT, None, 5),
            ("tier", PropertyDefinitionType.GROUP, 1, 2),
            ("tier", PropertyDefinitionType.GROUP, 0, 0),
            ("email", PropertyDefinitionType.PERSON, None, 0),
        ]:
            create_property_definition(
                team_id=self.team.pk,
                project_id=self.team.project_id,
                name=name,
                type=prop_type,
                group_type_index=group_type_index,
            )
            if queries:
                _log_usage(
                    self.team.pk,
                    PROPERTY_USAGE_APP_SOURCE,
                    property_usage_instance_id(prop_type.label.lower(), name, group_type_index),
                    count=queries,
                )

        response = execute_hogql_query(
            """
            SELECT d.name, d.type, d.group_type_index, u.queries
            FROM system.property_definitions AS d
            LEFT JOIN (
                SELECT name, type, group_type_index, sum(queries) AS queries
                FROM system.property_definition_usage
                GROUP BY name, type, group_type_index
            ) AS u
                ON u.name = d.name
                AND u.type = d.type
                AND ifNull(u.group_type_index, -1) = ifNull(d.group_type_index, -1)
            """,
            team=self.team,
            user=self.user,
        )

        assert sorted(response.results, key=str) == [
            ("email", "person", None, 0),
            ("plan", "event", None, 5),
            ("tier", "group", 0, 0),
            ("tier", "group", 1, 2),
        ]
