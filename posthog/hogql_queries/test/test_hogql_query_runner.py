from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

import time_machine
from posthog.test.base import (
    APIBaseTest,
    BaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    flush_persons_and_events,
)
from unittest.mock import MagicMock, patch

if TYPE_CHECKING:
    from unittest.mock import _patch

from parameterized import parameterized
from pydantic import ValidationError

from posthog.schema import (
    CachedHogQLQueryResponse,
    DateRange,
    HogQLFilters,
    HogQLPropertyFilter,
    HogQLQuery,
    HogQLQueryModifiers,
    HogQLQueryResponse,
    HogQLVariable,
    QueryStatus,
    SessionTableVersion,
)

from posthog.hogql import ast
from posthog.hogql.constants import LimitContext
from posthog.hogql.database.database import PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX
from posthog.hogql.errors import ExposedHogQLError, QueryError
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.user_query_validator import HOGQL_PERSONAL_API_KEY_OFFSET_ALLOWED_FLAG, OFFSET_NOT_ALLOWED_MESSAGE
from posthog.hogql.visitor import clear_locations

from posthog.caching.utils import ThresholdMode, staleness_threshold_map
from posthog.clickhouse.query_tagging import AccessMethod, tags_context
from posthog.constants import AvailableFeature
from posthog.hogql_queries.hogql_query_runner import (
    API_SQL_WINDOW_CACHE_AGE_FLAG,
    HogQLQueryRunner,
    range_based_freshness,
)
from posthog.hogql_queries.paginators import OFFSET_NEEDS_DEFAULT_ROW_LIMIT_MESSAGE
from posthog.hogql_queries.query_runner import CACHE_ENTRY_FRESHNESS_KEY, ExecutionMode
from posthog.hogql_queries.sql_freshness.classifier import SqlFreshness, freshness_record
from posthog.hogql_queries.sql_freshness.rules import FreshnessReason, Reject, SqlWindowClass
from posthog.models import OrganizationMembership, SharingConfiguration
from posthog.models.utils import UUIDT
from posthog.shared_link_user import SharedLinkUser

from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.access_control.backend.models.access_control import AccessControl
from products.managed_warehouse.backend.facade.query_labels import (
    MANAGED_TRINO_RAW_QUERY_STATUS_LABEL,
    MANAGED_WAREHOUSE_QUERY_STATUS_LABEL_PREFIX,
)
from products.product_analytics.backend.facade.models import InsightVariable
from products.warehouse_sources.backend.facade.models import MANAGED_WAREHOUSE_SOURCE_PREFIX, ExternalDataSource
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

PAST_RANGE = "select count() from events where timestamp >= '2026-10-01' and timestamp < '2026-10-28'"


def _freshness_flag(on: bool) -> "_patch[MagicMock]":
    return patch(
        "posthog.hogql_queries.query_runner.posthoganalytics.feature_enabled",
        side_effect=lambda key, *args, **kwargs: on and key == API_SQL_WINDOW_CACHE_AGE_FLAG,
    )


class TestHogQLQueryRunner(ClickhouseTestMixin, APIBaseTest):
    maxDiff = None
    random_uuid: str

    def _create_random_persons(self) -> str:
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        for index in range(10):
            _create_person(
                properties={
                    "email": f"jacob{index}@{random_uuid}.posthog.com",
                    "name": f"Mr Jacob {random_uuid}",
                    "random_uuid": random_uuid,
                    "index": index,
                },
                team=self.team,
                distinct_ids=[f"id-{random_uuid}-{index}"],
                is_identified=True,
            )
            _create_event(
                distinct_id=f"id-{random_uuid}-{index}",
                event=f"clicky-{index}",
                team=self.team,
            )
        flush_persons_and_events()
        return random_uuid

    def _create_runner(self, query: HogQLQuery) -> HogQLQueryRunner:
        return HogQLQueryRunner(team=self.team, query=query)

    def setUp(self):
        super().setUp()
        self.random_uuid = self._create_random_persons()

    def test_calculate_with_query_modifiers_matches_unthreaded_executor_sql(self):
        # The runner hands the executor a context wired to its shared database, which is
        # built from the runner's resolved modifiers. Query-level modifiers reshape that
        # database (e.g. which sessions table backs `sessions`), so the printed SQL must
        # match what the executor produces when it builds the database itself.
        query = "select count() from sessions limit 1"
        modifiers = HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V1)
        runner = self._create_runner(HogQLQuery(query=query, modifiers=modifiers))
        threaded = runner.calculate()
        baseline = execute_hogql_query(query=query, team=self.team, modifiers=modifiers)
        assert threaded.clickhouse == baseline.clickhouse

    def test_calculate_reports_modifiers_matching_its_shared_database(self):
        # The shared database is built from the runner's resolved modifiers, which prefer the
        # constructor modifiers over the query's own. The executor must run and report those same
        # modifiers, or a caller that sets both gets SQL built for one schema and a response that
        # describes another. sessionTableVersion picks which table backs `sessions`.
        query = "select count() from sessions limit 1"
        runner = HogQLQueryRunner(
            team=self.team,
            query=HogQLQuery(query=query, modifiers=HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V2)),
            modifiers=HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V1),
        )
        response = runner.calculate()
        baseline = execute_hogql_query(
            query=query, team=self.team, modifiers=HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V1)
        )
        # SQL is built from the shared database's modifiers (V1), and the reported modifiers agree.
        assert response.clickhouse == baseline.clickhouse
        assert response.modifiers is not None
        assert response.modifiers.sessionTableVersion == SessionTableVersion.V1
        assert runner.get_cache_payload()["hogql_modifier_precedence"] == "runner"

    def test_default_hogql_query(self):
        runner = self._create_runner(HogQLQuery(query="select count(event) from events"))
        query = runner.to_query()
        query = clear_locations(query)
        expected = ast.SelectQuery(
            select=[ast.Call(name="count", args=[ast.Field(chain=["event"])])],
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
        )
        self.assertEqual(clear_locations(query), expected)
        response = runner.calculate()
        self.assertEqual(response.results[0][0], 10)

        self.assertEqual(response.hasMore, False)
        self.assertIsNotNone(response.limit)

    @parameterized.expand(
        [
            ("default_complete", None, 100, 100, False, 100),
            ("default_truncated", None, 168, 100, True, 100),
            ("requested_truncated", 500, 600, 500, True, 500),
            ("requested_complete", 500, 300, 300, False, 500),
            ("requested_above_cap", 60000, 50001, 49999, True, 49999),
        ]
    )
    def test_default_row_limit_flags_truncated_results(
        self, _name, requested_limit, row_count, returned, has_more, reported_limit
    ):
        response = self._create_runner(
            HogQLQuery(query=f"SELECT number FROM numbers({row_count})", limit=requested_limit)
        ).calculate()
        assert response.results is not None
        assert len(response.results) == returned
        assert response.hasMore is has_more
        assert response.limit == reported_limit

    def test_default_hogql_query_with_limit(self):
        runner = self._create_runner(HogQLQuery(query="select event from events limit 5", limit=500))
        response = runner.calculate()
        assert response.results is not None
        self.assertEqual(len(response.results), 5)
        self.assertNotIn("hasMore", response)

    @parameterized.expand(
        [
            ("own_limit", "SELECT number FROM numbers(10) ORDER BY number LIMIT 5", {}, LimitContext.QUERY),
            ("union", "SELECT 1 AS n UNION ALL SELECT 2 AS n", {}, LimitContext.QUERY),
            ("raw_sql", "SELECT 1", {"sendRawQuery": True, "connectionId": "conn_example"}, LimitContext.QUERY),
            ("alert", "SELECT number FROM numbers(10)", {}, LimitContext.SQL_ALERT),
        ]
    )
    def test_offset_without_default_row_limit_is_rejected(
        self, _name: str, sql: str, query_fields: dict, limit_context: LimitContext
    ) -> None:
        runner = HogQLQueryRunner(
            team=self.team, query=HogQLQuery(query=sql, offset=3, **query_fields), limit_context=limit_context
        )
        with self.assertRaises(ExposedHogQLError) as ctx:
            runner.calculate()
        assert str(ctx.exception) == OFFSET_NEEDS_DEFAULT_ROW_LIMIT_MESSAGE

    def test_negative_offset_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            HogQLQuery(query="SELECT 1", offset=-1)

    @parameterized.expand([(3, False), (4, True)])
    def test_alert_explicit_limit_probes_one_extra_row(self, row_count, has_more):
        query = HogQLQuery(query=f"SELECT arrayJoin(range({row_count + 2})) AS value ORDER BY value LIMIT 3 OFFSET 2")
        runner = HogQLQueryRunner(query=query, team=self.team, limit_context=LimitContext.SQL_ALERT)
        normal = HogQLQueryRunner(query=query, team=self.team, limit_context=LimitContext.QUERY_ASYNC)
        assert runner.get_cache_key() != normal.get_cache_key()
        response = runner.calculate()
        assert response.results == [(2,), (3,), (4,)]
        assert response.hasMore is has_more
        normal_response = normal.calculate()
        assert normal_response.results == response.results
        assert normal_response.hasMore is None
        assert query.query.endswith("LIMIT 3 OFFSET 2")

    def test_hogql_query_filters(self):
        runner = self._create_runner(
            HogQLQuery(
                query="select count(event) from events where {filters}",
                filters=HogQLFilters(properties=[HogQLPropertyFilter(key="event='clicky-3'")]),
            )
        )
        query = runner.to_query()
        query = clear_locations(query)
        expected = ast.SelectQuery(
            select=[ast.Call(name="count", args=[ast.Field(chain=["event"])])],
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
            where=ast.CompareOperation(
                left=ast.Field(chain=["event"]),
                op=ast.CompareOperationOp.Eq,
                right=ast.Constant(value="clicky-3"),
            ),
        )
        self.assertEqual(clear_locations(query), expected)
        response = runner.calculate()
        self.assertEqual(response.results[0][0], 1)

    def test_hogql_query_values(self):
        runner = self._create_runner(
            HogQLQuery(
                query="select count(event) from events where event={e}",
                values={"e": "clicky-3"},
            )
        )
        query = runner.to_query()
        query = clear_locations(query)
        expected = ast.SelectQuery(
            select=[ast.Call(name="count", args=[ast.Field(chain=["event"])])],
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
            where=ast.CompareOperation(
                left=ast.Field(chain=["event"]),
                op=ast.CompareOperationOp.Eq,
                right=ast.Constant(value="clicky-3"),
            ),
        )
        self.assertEqual(clear_locations(query), expected)
        response = runner.calculate()
        self.assertEqual(response.results[0][0], 1)

    @parameterized.expand([("values",), ("variables",)])
    def test_filters_placeholder_with_values_or_variables(self, source: str) -> None:
        if source == "values":
            query = HogQLQuery(
                query="select count(event) from events where event = {e} and {filters}",
                values={"e": "clicky-3"},
                filters=HogQLFilters(dateRange=DateRange(date_from="-7d")),
            )
        else:
            variable = InsightVariable.objects.create(team=self.team, name="E", code_name="e", type="String")
            query = HogQLQuery(
                query="select count(event) from events where event = {variables.e} and {filters}",
                variables={
                    str(variable.id): HogQLVariable(code_name="e", variableId=str(variable.id), value="clicky-3")
                },
            )
        response = self._create_runner(query).calculate()
        self.assertEqual(response.results[0][0], 1)

    def test_cache_target_age_is_two_hours_in_future_after_run(self):
        runner = self._create_runner(HogQLQuery(query="select count(event) from events"))

        fixed_now = datetime(2023, 1, 1, 12, 0, 0, tzinfo=UTC)
        expected_target_age = fixed_now + staleness_threshold_map[ThresholdMode.DEFAULT]["day"]

        with patch("posthog.hogql_queries.query_runner.datetime") as mock_datetime:
            mock_datetime.now.return_value = fixed_now
            mock_datetime.timezone.utc = UTC

            response = cast(CachedHogQLQueryResponse, runner.run())

            self.assertIsNotNone(response.cache_target_age)
            self.assertIsNone(response.column_formats)
            self.assertEqual(response.cache_target_age, expected_target_age)

    @parameterized.expand(
        [
            # system.information_schema.* mirrors mutable data-catalog state, so it must never be
            # served from the query cache — recompute every time regardless of the caller's mode.
            ("metrics", "select name, status from system.information_schema.metrics", True),
            ("tables", "select * from system.information_schema.tables", True),
            ("relationships", "select * from system.information_schema.relationships", True),
            ("columns", "select * from system.information_schema.columns", True),
            # system.activity_logs is floored to the plan's retention window, which moves with the clock,
            # so a stored row outlives the entitlement that let it be read.
            ("activity_logs", "select * from system.activity_logs", True),
            ("other_system_table", "select id, name from system.insights", False),
            ("events", "select count(event) from events", False),
            ("unparseable", "INVALID SQL SYNTAX", False),
        ]
    )
    def test_requires_fresh_calculation(self, _name: str, query: str, expected: bool):
        runner = self._create_runner(HogQLQuery(query=query))
        self.assertEqual(runner.requires_fresh_calculation(), expected)

    def test_requires_fresh_calculation_false_for_external_connection(self):
        # External-connection queries run against an upstream source, never the ClickHouse catalog,
        # so they keep normal caching even if the text happens to reference information_schema.
        runner = self._create_runner(
            HogQLQuery(query="select * from system.information_schema.metrics", connectionId="conn-123")
        )
        self.assertFalse(runner.requires_fresh_calculation())

    def test_variables_in_hog_expression(self):
        variable = InsightVariable.objects.create(team=self.team, name="Foo", code_name="foo", type="Boolean")
        variable_id = str(variable.id)

        runner = self._create_runner(
            HogQLQuery(
                query="select {variables.foo ? 'exists' : 'does not'}",
                variables={
                    variable_id: HogQLVariable(code_name=variable.code_name, variableId=variable_id, value=True)
                },
            )
        )

        response = runner.calculate()
        self.assertEqual(response.results[0][0], "exists")

    def test_variables_in_hog_expression_sql(self):
        variable = InsightVariable.objects.create(team=self.team, name="Bar", code_name="bar", type="Boolean")
        variable_id = str(variable.id)

        _create_event(distinct_id=f"id-{self.random_uuid}-3", event="clicky-3", team=self.team)
        flush_persons_and_events()

        query = "select count() from events where {variables.bar ? sql(event = 'clicky-3') : sql(event = 'clicky-4')}"

        runner_true = self._create_runner(
            HogQLQuery(
                query=query,
                variables={
                    variable_id: HogQLVariable(code_name=variable.code_name, variableId=variable_id, value=True)
                },
            )
        )
        result_true = runner_true.calculate()
        self.assertEqual(result_true.results[0][0], 2)

        runner_false = self._create_runner(
            HogQLQuery(
                query=query,
                variables={
                    variable_id: HogQLVariable(code_name=variable.code_name, variableId=variable_id, value=False)
                },
            )
        )
        result_false = runner_false.calculate()
        self.assertEqual(result_false.results[0][0], 1)

    def test_invalid_connection_id_raises_exposed_hogql_error(self):
        runner = self._create_runner(
            HogQLQuery(
                query="select 1",
                connectionId=str(UUIDT()),
            )
        )

        with self.assertRaises(ExposedHogQLError):
            runner.calculate()

    def test_validate_direct_connection_allows_shared_link_user(self):
        source = ExternalDataSource.objects.create(
            source_id="shared-source",
            connection_id="shared-connection",
            destination_id="shared-destination",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            direct_query_enabled=True,
            job_inputs={
                "host": "shared.example.com",
                "port": 5432,
                "database": "db",
                "user": "u",
                "password": "p",
                "schema": "public",
            },
        )
        sharing_config = SharingConfiguration.objects.create(team=self.team, enabled=True)
        shared_user = SharedLinkUser(sharing_config)

        runner = HogQLQueryRunner(
            team=self.team,
            query=HogQLQuery(query="select 1", connectionId=str(source.id)),
            user=shared_user,
        )
        runner._validate_direct_connection()
        self.assertTrue(runner._direct_connection_validated)

    def test_validate_query_runner_access_blocks_unauthorized_member(self):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            direct_query_enabled=True,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            access_level="none",
        )

        runner = HogQLQueryRunner(
            team=self.team,
            query=HogQLQuery(query="select 1", connectionId=str(source.id)),
        )

        with self.assertRaises(UserAccessControlError):
            runner.validate_query_runner_access(self.user)

    @patch("posthog.hogql.direct_connection.raw_query_denied_by_table_access", return_value=True)
    def test_validate_query_runner_access_blocks_send_raw_query_when_table_access_denied(self, mock_raw_denied):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            direct_query_enabled=True,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )

        runner = HogQLQueryRunner(
            team=self.team,
            query=HogQLQuery(query="select 1", connectionId=str(source.id), sendRawQuery=True),
        )

        with self.assertRaises(UserAccessControlError):
            runner.validate_query_runner_access(self.user)

    @parameterized.expand(
        [(False, "project_reader"), (False, "duckgres_service"), (True, "duckgres_service"), (True, "project_reader")]
    )
    @patch("posthoganalytics.feature_enabled")
    @patch(
        "posthog.permissions.posthog_feature_flag_enabled",
        side_effect=AssertionError("managed warehouse query execution must not evaluate a product feature flag"),
    )
    @patch("posthog.hogql_queries.hogql_query_runner.execute_hogql_query")
    def test_managed_warehouse_cache_and_status_follow_selected_engine(
        self,
        trino: bool,
        credential_kind: str,
        mock_execute_hogql_query: MagicMock,
        feature_flag_lookup: MagicMock,
        engine_flag: MagicMock,
    ) -> None:
        engine_flag.return_value = trino
        source = ExternalDataSource.objects.create(
            source_id="managed-source",
            connection_id="managed-connection",
            destination_id="managed-destination",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            prefix=MANAGED_WAREHOUSE_SOURCE_PREFIX,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            direct_query_enabled=True,
            connection_metadata={
                "engine": "duckdb",
                "system_managed": True,
                "credential_kind": credential_kind,
                "reader_configured": True,
                "lifecycle_generation": 1,
            },
            job_inputs={
                "host": "managed.example.com",
                "port": 5432,
                "database": "ducklake",
                "user": f"posthog_team_{self.team.id}",
                "password": "reader-password",
            },
        )
        if credential_kind == "duckgres_service":
            source.job_inputs = {}
            source.save(update_fields=["job_inputs"])
        query = HogQLQuery(query="select 1::int as value", connectionId=str(source.id), sendRawQuery=True)
        mock_execute_hogql_query.return_value = HogQLQueryResponse(results=[(1,)], columns=["value"], types=[])

        runner = self._create_runner(query)
        expected_query_status_labels = [f"{MANAGED_WAREHOUSE_QUERY_STATUS_LABEL_PREFIX}{source.id}"]
        if credential_kind == "duckgres_service":
            expected_query_status_labels.append(MANAGED_TRINO_RAW_QUERY_STATUS_LABEL)
        self.assertEqual(runner.query_status_labels(), expected_query_status_labels)
        built_in_cache_key = runner.get_cache_key()
        response = cast(
            HogQLQueryResponse,
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS),
        )
        self.assertEqual(response.results, [(1,)])

        with patch(
            "posthog.hogql_queries.query_runner.enqueue_process_query_task",
            return_value=QueryStatus(id="managed-query", team_id=self.team.id),
        ) as enqueue_process_query_task:
            self._create_runner(query).run(execution_mode=ExecutionMode.CALCULATE_ASYNC_ALWAYS)
        self.assertEqual(
            [
                label
                for label in enqueue_process_query_task.call_args.kwargs["labels"]
                if not label.startswith(PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX)
            ],
            expected_query_status_labels,
        )

        second_runner = self._create_runner(query)
        self.assertEqual(second_runner.query_status_labels(), expected_query_status_labels)
        self.assertEqual(second_runner.get_cache_key(), built_in_cache_key)
        second_response = cast(
            HogQLQueryResponse,
            second_runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS),
        )
        self.assertEqual(second_response.results, [(1,)])

        with patch("posthoganalytics.feature_enabled", return_value=not trino):
            if credential_kind == "duckgres_service":
                self.assertNotEqual(self._create_runner(query).get_cache_key(), built_in_cache_key)
            else:
                self.assertEqual(self._create_runner(query).get_cache_key(), built_in_cache_key)

        assert isinstance(source.connection_metadata, dict)
        source.connection_metadata["reader_configured"] = False
        source.connection_metadata["lifecycle_generation"] = -1
        source.save(update_fields=["connection_metadata"])
        with self.assertRaisesMessage(ExposedHogQLError, "Invalid connectionId"):
            self._create_runner(query).run()

        self.assertEqual(mock_execute_hogql_query.call_count, 2)
        feature_flag_lookup.assert_not_called()

    def test_legacy_managed_cache_and_status_are_stable(self) -> None:
        source = ExternalDataSource.objects.create(
            source_id="managed-source",
            connection_id="managed-connection",
            destination_id="managed-destination",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            prefix=MANAGED_WAREHOUSE_SOURCE_PREFIX,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            direct_query_enabled=True,
            connection_metadata={
                "engine": "duckdb",
                "system_managed": True,
                "credential_kind": "org_root",
            },
            job_inputs={
                "host": "managed.example.com",
                "port": 5432,
                "database": "ducklake",
                "user": "org-root",
                "password": "root-password",
            },
        )
        query = HogQLQuery(query="select 1::int as value", connectionId=str(source.id), sendRawQuery=True)

        first_runner = self._create_runner(query)
        self.assertEqual(first_runner.query_status_labels(), [MANAGED_TRINO_RAW_QUERY_STATUS_LABEL])
        self.assertNotIn("managed_warehouse_sql_mode", first_runner.get_cache_payload())
        first_cache_key = first_runner.get_cache_key()

        second_runner = self._create_runner(query)
        self.assertEqual(second_runner.query_status_labels(), [MANAGED_TRINO_RAW_QUERY_STATUS_LABEL])
        self.assertEqual(second_runner.get_cache_key(), first_cache_key)

    @patch("posthog.hogql_queries.hogql_query_runner.execute_hogql_query")
    def test_send_raw_query_uses_raw_query_string_for_direct_connections(self, mock_execute_hogql_query):
        source = ExternalDataSource.objects.create(
            source_id="selected-upstream-source",
            connection_id="selected-connection",
            destination_id="destination-1",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
        )
        mock_execute_hogql_query.return_value = HogQLQueryResponse(results=[(1,)], columns=["value"], types=[])

        runner = self._create_runner(
            HogQLQuery(
                query="select 1::int as value",
                connectionId=str(source.id),
                sendRawQuery=True,
            )
        )

        response = runner.calculate()

        self.assertEqual(response.results, [(1,)])
        mock_execute_hogql_query.assert_called_once()
        self.assertEqual(mock_execute_hogql_query.call_args.kwargs["query"], "select 1::int as value")
        self.assertEqual(mock_execute_hogql_query.call_args.kwargs["connection_id"], str(source.id))
        self.assertEqual(mock_execute_hogql_query.call_args.kwargs["send_raw_query"], True)

    @patch("posthog.hogql_queries.hogql_query_runner.execute_hogql_query")
    def test_send_raw_query_is_ignored_without_direct_connection(self, mock_execute_hogql_query):
        mock_execute_hogql_query.return_value = HogQLQueryResponse(results=[(10,)], columns=["count"], types=[])

        runner = self._create_runner(
            HogQLQuery(
                query="select count(event) from events limit 100",
                sendRawQuery=True,
            )
        )

        response = runner.calculate()

        self.assertEqual(response.results, [(10,)])
        mock_execute_hogql_query.assert_called_once()
        self.assertIsInstance(mock_execute_hogql_query.call_args.kwargs["query"], ast.SelectQuery)
        self.assertNotIn("send_raw_query", mock_execute_hogql_query.call_args.kwargs)

    def test_soft_deleted_connection_id_raises_exposed_hogql_error(self):
        source = ExternalDataSource.objects.create(
            source_id="selected-upstream-source",
            connection_id="selected-connection",
            destination_id="destination-1",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            deleted=True,
        )
        runner = self._create_runner(
            HogQLQuery(
                query="select 1",
                connectionId=str(source.id),
            )
        )

        with self.assertRaises(ExposedHogQLError):
            runner.calculate()

    def test_non_direct_connection_id_raises_exposed_hogql_error(self):
        source = ExternalDataSource.objects.create(
            source_id="selected-upstream-source",
            connection_id="selected-connection",
            destination_id="destination-1",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
        )

        runner = self._create_runner(
            HogQLQuery(
                query="select * from stripe.customers limit 1",
                connectionId=str(source.id),
            )
        )

        with self.assertRaises(ExposedHogQLError):
            runner.calculate()

    @parameterized.expand(
        [
            # Plain OFFSET on SelectQuery
            ("top_level", "select event from events limit 10 offset 5"),
            # Recursion into a subquery
            ("subquery", "select * from (select event from events limit 10 offset 5) sub"),
            # Distinct AST node: SelectSetQuery.offset (OFFSET at UNION level)
            (
                "select_set_outer",
                "(select event from events limit 5) union all (select event from events limit 5) limit 10 offset 5",
            ),
            # Distinct AST node: LimitByExpr.offset_value
            ("limit_by", "select event, timestamp from events limit 5 by event offset 10"),
            # OFFSET arrives via placeholder — proves hook runs after to_query() substitution.
            ("placeholder", "select event from events limit 10 offset {o}"),
            ("offset_field", "select event from events"),
        ]
    )
    @patch("posthoganalytics.feature_enabled", return_value=False)
    def test_query_service_rejects_offset(self, _name, sql, _mock_flag):
        values = {"o": 50} if "{o}" in sql else None
        offset = 50 if _name == "offset_field" else None
        runner = self._create_runner(HogQLQuery(query=sql, values=values, offset=offset))
        runner.is_query_service = True

        with self.assertRaises(QueryError) as ctx:
            runner.calculate()
        self.assertEqual(OFFSET_NOT_ALLOWED_MESSAGE, str(ctx.exception))

    @patch("posthoganalytics.feature_enabled", return_value=True)
    def test_query_service_allows_offset_when_org_on_allow_list(self, _mock_flag):
        # Grandfathered via the allow-list flag → query passes through to execution.
        runner = self._create_runner(HogQLQuery(query="select event from events limit 10 offset 5"))
        runner.is_query_service = True

        response = runner.calculate()
        self.assertEqual(len(response.results), 5)

    def test_query_service_fails_open_when_flag_service_errors(self):
        # Flag-service outage must not cascade into rejecting previously-valid traffic.
        # Scope the error to our flag only — a blanket raise would break unrelated flag checks
        # downstream in the query execution path.
        def flag_side_effect(flag, *_args, **_kwargs):
            if flag == HOGQL_PERSONAL_API_KEY_OFFSET_ALLOWED_FLAG:
                raise RuntimeError("flag service down")
            return False

        runner = self._create_runner(HogQLQuery(query="select event from events limit 10 offset 5"))
        runner.is_query_service = True

        with patch("posthoganalytics.feature_enabled", side_effect=flag_side_effect):
            response = runner.calculate()
        self.assertEqual(len(response.results), 5)

    def test_query_service_runs_do_not_share_a_flight_with_app_runs(self):
        app_runner = self._create_runner(HogQLQuery(query="select event from events limit 1"))
        service_runner = self._create_runner(HogQLQuery(query="select event from events limit 1"))
        service_runner.is_query_service = True
        with patch(
            "posthog.hogql_queries.hogql_query_runner.app_settings.API_QUERIES_LEGACY_TEAM_LIST", {self.team.pk + 1}
        ):
            assert (service_runner.get_cache_key(), service_runner.single_flight_variant()) != (
                app_runner.get_cache_key(),
                app_runner.single_flight_variant(),
            )

    @parameterized.expand(
        [
            ("personal_api_key", AccessMethod.PERSONAL_API_KEY, LimitContext.QUERY, True),
            ("project_secret_api_key", AccessMethod.PROJECT_SECRET_API_KEY, LimitContext.QUERY, True),
            ("oauth", AccessMethod.OAUTH, LimitContext.QUERY, False),
            ("api_key_with_extended_time", AccessMethod.PERSONAL_API_KEY, LimitContext.QUERY_ASYNC, False),
        ]
    )
    def test_api_key_cap_applies_without_query_service(self, _name, access_method, limit_context, capped):
        runner = HogQLQueryRunner(
            team=self.team,
            query=HogQLQuery(query="select event from events limit 1"),
            limit_context=limit_context,
        )
        with (
            patch(
                "posthog.hogql_queries.hogql_query_runner.app_settings.API_QUERIES_LEGACY_TEAM_LIST",
                {self.team.pk + 1},
            ),
            tags_context(access_method=access_method),
        ):
            variant = runner.single_flight_variant()
            clickhouse_sql = runner.calculate().clickhouse
        assert clickhouse_sql is not None
        assert variant.endswith(":max_execution_time=10") is capped
        assert ("max_execution_time=10," in clickhouse_sql) is capped
        assert ("max_threads=60" in clickhouse_sql) is capped

    @patch("posthoganalytics.feature_enabled", return_value=False)
    def test_non_query_service_allows_offset(self, _mock_flag):
        # Product queries (Trends/Funnels/etc.) have is_query_service=False — must pass through
        # even when the flag says "deny everything." Guards the `if self.is_query_service:` gate.
        runner = self._create_runner(HogQLQuery(query="select event from events limit 10 offset 5"))

        response = runner.calculate()
        self.assertEqual(len(response.results), 5)

    def test_api_key_result_stays_cached_for_its_window(self) -> None:
        query = HogQLQuery(
            query=f"select count() from events where timestamp > now() - interval 7 day and event != '{self.random_uuid}'"
        )
        with (
            _freshness_flag(on=True),
            tags_context(access_method="personal_api_key"),
            patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report,
        ):
            with time_machine.travel("2026-10-29T15:00:00Z", tick=False):
                first = self._create_runner(query).run()
                first_event = report.call_args.args[1]
            with time_machine.travel("2026-10-29T15:10:00Z", tick=False):
                second = self._create_runner(query).run()
                second_event = report.call_args.args[1]
        assert (getattr(first, "is_cached", None), getattr(second, "is_cached", None)) == (False, True)
        expiry = datetime(2026, 10, 29, 16, 0, tzinfo=UTC)
        assert (getattr(first, "cache_target_age", None), getattr(second, "cache_target_age", None)) == (
            expiry,
            expiry,
        )
        expected_properties = {
            "sql_cache_window": "up_to_now_long",
            "sql_cache_fresh_until": expiry.isoformat(),
            "sql_cache_reason": "window_age",
        }
        for event in (first_event, second_event):
            assert {key: value for key, value in event.items() if key.startswith("sql_cache_")} == expected_properties

    def test_recompute_drops_window_inherited_from_the_cached_entry(self) -> None:
        runner = self._create_runner(
            HogQLQuery(query="select count() from events where timestamp > now() - interval 7 day")
        )
        runner._read_cache_entry_freshness(
            {
                "window": "up_to_now_long",
                "fresh_until": "2020-01-01T00:00:00+00:00",
                "reason": "window_age",
            }
        )
        runner.calculate()
        assert CACHE_ENTRY_FRESHNESS_KEY not in runner._cache_entry_with_freshness({})


class TestHogQLQueryRunnerRangeFreshness(BaseTest):
    @parameterized.expand(
        [
            ("week_range_outlives_the_minute_rule", True, "-7d", timedelta(minutes=10), False, "day"),
            ("week_range_expires_on_the_day_rule", True, "-7d", timedelta(hours=7), True, "day"),
            ("hour_range_keeps_the_minute_rule", True, "-1h", timedelta(minutes=10), True, "minute"),
            ("day_range_uses_the_hour_rule", True, "-1d", timedelta(minutes=30), False, "hour"),
            ("year_range_uses_the_week_rule", True, "-180d", timedelta(hours=12), False, "week"),
            ("absolute_range_keeps_the_minute_rule", True, "2026-10-01", timedelta(minutes=10), True, None),
            ("overflowing_range_keeps_the_minute_rule", True, "-1000000d", timedelta(minutes=10), True, None),
            ("outside_the_batch_keeps_the_minute_rule", False, "-7d", timedelta(minutes=10), True, None),
        ]
    )
    @time_machine.travel("2026-10-29T15:00:00Z", tick=False)
    def test_relative_range_sets_staleness_only_under_range_based_freshness(
        self,
        _name: str,
        in_batch: bool,
        date_from: str,
        age: timedelta,
        expected_stale: bool,
        expected_interval: str | None,
    ) -> None:
        query = HogQLQuery(query="select 1", filters=HogQLFilters(dateRange=DateRange(date_from=date_from)))
        if in_batch:
            with range_based_freshness():
                runner = HogQLQueryRunner(team=self.team, query=query)
        else:
            runner = HogQLQueryRunner(team=self.team, query=query)
        last_refresh = datetime(2026, 10, 29, 15, 0, tzinfo=UTC) - age

        assert runner._is_stale_for_request(last_refresh=last_refresh) == expected_stale
        assert (
            runner.cache_target_age(last_refresh)
            == last_refresh + staleness_threshold_map[ThresholdMode.DEFAULT]["day"]
        )
        assert runner._runner_event_properties().get("range_freshness_interval") == expected_interval


class TestHogQLQueryRunnerApiSqlFreshness(BaseTest):
    @parameterized.expand(
        [
            ("api_key_uses_its_window", "personal_api_key", True, True, timedelta(hours=1), False, False),
            ("expired_window_is_stale", "personal_api_key", True, True, timedelta(minutes=-1), False, True),
            ("lazy_read_keeps_the_longer_default", "personal_api_key", True, True, timedelta(minutes=-1), True, False),
            ("app_keeps_default", None, True, True, timedelta(hours=1), False, True),
            ("flag_off_keeps_default", "personal_api_key", False, True, timedelta(hours=1), False, True),
            ("entry_recomputed_without_window", "personal_api_key", True, False, timedelta(hours=1), False, True),
        ]
    )
    @time_machine.travel("2026-10-29T15:00:00Z", tick=False)
    def test_entry_window_age_applies_only_to_flagged_api_key_reads(
        self,
        _name: str,
        access_method: str | None,
        flag_on: bool,
        entry_has_window: bool,
        fresh_for: timedelta,
        lazy: bool,
        expected_stale: bool,
    ) -> None:
        now = datetime(2026, 10, 29, 15, 0, tzinfo=UTC)
        window = SqlFreshness(
            window=SqlWindowClass.UP_TO_NOW_LONG, fresh_until=now + fresh_for, reason=FreshnessReason.WINDOW_AGE
        )
        with _freshness_flag(on=flag_on), tags_context(access_method=access_method):
            runner = HogQLQueryRunner(team=self.team, query=HogQLQuery(query="select 1"))
            runner._read_cache_entry_freshness(freshness_record(window) if entry_has_window else None)
            stale = runner._is_stale_for_request(last_refresh=now - timedelta(minutes=10), lazy=lazy)
        assert stale is expected_stale

    @time_machine.travel("2026-10-29T15:00:00Z", tick=False)
    def test_entry_window_age_overrides_the_range_rule(self) -> None:
        now = datetime(2026, 10, 29, 15, 0, tzinfo=UTC)
        window = SqlFreshness(
            window=SqlWindowClass.UP_TO_NOW_LONG,
            fresh_until=now + timedelta(hours=1),
            reason=FreshnessReason.WINDOW_AGE,
        )
        query = HogQLQuery(query="select 1", filters=HogQLFilters(dateRange=DateRange(date_from="-180d")))
        last_refresh = now - timedelta(minutes=10)
        with _freshness_flag(on=True), tags_context(access_method="personal_api_key"), range_based_freshness():
            runner = HogQLQueryRunner(team=self.team, query=query)
            runner._read_cache_entry_freshness(freshness_record(window))
            assert runner.range_target_age(last_refresh) == runner.cache_target_age(last_refresh)

    def _built_freshness(self, query: HogQLQuery) -> SqlFreshness | Reject | None:
        with _freshness_flag(on=True), tags_context(access_method="personal_api_key"):
            runner = HogQLQueryRunner(team=self.team, query=query)
            runner._build_query()
        return runner._sql_classification

    @parameterized.expand(
        [
            ("filters", f"{PAST_RANGE} and {{filters}}", False),
            (
                "filters_in_a_cte",
                f"with e as (select event from events where {{filters}}) {PAST_RANGE} and event in (select event from e)",
                False,
            ),
            ("variable", f"{PAST_RANGE} and event != {{variables.event_name}}", True),
            ("expression", f"{PAST_RANGE} and event != {{toString(now())}}", False),
        ]
    )
    @time_machine.travel("2026-10-29T15:00:00Z", tick=False)
    def test_placeholders_keep_default_age(self, _name: str, query: str, uses_variable: bool) -> None:
        variable = InsightVariable.objects.create(team=self.team, name="Event", code_name="event_name", type="String")
        freshness = self._built_freshness(
            HogQLQuery(
                query=query,
                filters=HogQLFilters(dateRange=DateRange(date_from="-3d")),
                variables={
                    str(variable.id): HogQLVariable(code_name="event_name", variableId=str(variable.id), value="x")
                }
                if uses_variable
                else None,
            )
        )
        assert freshness == Reject(reason=FreshnessReason.UNSUPPORTED_PLACEHOLDER)

    def test_classifier_error_keeps_default_age(self) -> None:
        with (
            patch("posthog.hogql_queries.sql_freshness.classifier.fresh_until", side_effect=RuntimeError),
            patch("posthog.hogql_queries.sql_freshness.classifier.capture_exception") as capture,
        ):
            freshness = self._built_freshness(HogQLQuery(query=PAST_RANGE))
        assert freshness == Reject(reason=FreshnessReason.UNPARSEABLE)
        assert capture.call_args.args[1] == {"context": "sql_freshness_classification"}

    @time_machine.travel("2026-10-29T15:00:00Z", tick=False)
    def test_named_values_read_as_literals(self) -> None:
        freshness = self._built_freshness(
            HogQLQuery(
                query="select count() from events where timestamp >= {start} and timestamp < {end}",
                values={"start": "2026-10-01", "end": "2026-10-15"},
            )
        )
        assert isinstance(freshness, SqlFreshness)
        assert freshness.window == SqlWindowClass.FIXED_PAST

    @parameterized.expand([("project_timezone", None, "fixed_past"), ("utc", False, "up_to_now_long")])
    def test_bounds_follow_the_query_timezone(
        self, _name: str, convert_to_project_timezone: bool | None, expected_window: str
    ) -> None:
        self.team.timezone = "Asia/Tokyo"
        self.team.save()
        query = HogQLQuery(
            query="select count() from events where timestamp >= '2026-10-20' and timestamp < '2026-10-29'",
            modifiers=HogQLQueryModifiers(convertToProjectTimezone=convert_to_project_timezone),
        )
        with time_machine.travel(datetime(2026, 10, 28, 16, 0, tzinfo=UTC), tick=False):
            freshness = self._built_freshness(query)
        assert isinstance(freshness, SqlFreshness)
        assert freshness.window.value == expected_window
