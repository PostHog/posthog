import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    BaseTest,
    ClickhouseTestMixin,
    NewEventsSchemaSnapshotExtension,
    _create_event,
    _create_person,
    flush_persons_and_events,
)
from unittest import mock
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.schema import (
    DateRange,
    EventPropertyFilter,
    HogQLFilters,
    HogQLQueryModifiers,
    HogQLVariable,
    PersonsOnEventsMode,
    QueryTiming,
    SessionPropertyFilter,
)

from posthog.hogql import ast
from posthog.hogql.batch import BatchQueryResult
from posthog.hogql.compilation import COMPILATION_TIMEOUT_SECONDS
from posthog.hogql.constants import HogQLGlobalSettings, HogQLQuerySettings, LimitContext, get_default_limit_for_context
from posthog.hogql.context import HogQLContext
from posthog.hogql.direct_connection import INVALID_CONNECTION_ID_ERROR, get_direct_connection_source
from posthog.hogql.errors import ExposedHogQLError, QueryError
from posthog.hogql.multi_query import MultiQueryPlanner
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_ast_for_printing as unmocked_prepare_ast_for_printing
from posthog.hogql.property import property_to_expr
from posthog.hogql.property_access_types import RestrictedProperty
from posthog.hogql.query import HogQLQueryExecutor, columns_with_type, execute_hogql_query
from posthog.hogql.query_stats import query_stats_scope, record
from posthog.hogql.sharing_rules import CountFusionRule, SameAggregationTopNRule
from posthog.hogql.test.utils import (
    execute_hogql_query_with_timings,
    json_dynamic_read_sql,
    pretty_print_in_tests,
    pretty_print_response_in_tests,
)

from posthog.clickhouse.adhoc_events_deletion import ADHOC_EVENTS_DELETION_TABLE, ADHOC_EVENTS_DELETION_TABLE_SQL
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import Workload
from posthog.errors import CHQueryErrorS3Error, CHQueryErrorUnknownType, InternalCHQueryError, unknown_type_error
from posthog.exceptions import ClickHouseQueryMemoryLimitExceeded, ClickHouseQueryTimeOut
from posthog.models.exchange_rate.currencies import SUPPORTED_CURRENCY_CODES
from posthog.models.group.util import create_group
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.team import Team
from posthog.session_recordings.queries.test.session_replay_sql import produce_replay_summary
from posthog.settings import HOGQL_INCREASED_MAX_EXECUTION_TIME
from posthog.shared_link_user import SharedLinkUser
from posthog.synthetic_user import SyntheticUser
from posthog.test.test_utils import create_group_type_mapping_without_created_at
from posthog.uuidt import UUIDT, uuid7

from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.util import recalculate_cohortpeople
from products.event_definitions.backend.models import PropertyDefinition
from products.product_analytics.backend.facade.models import InsightVariable
from products.warehouse_sources.backend.facade.models import ExternalDataSource
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType


class TestQuery(ClickhouseTestMixin, APIBaseTest):
    maxDiff = None
    allow_dual_schema_snapshots = True

    def test_default_numeric_conversions_preserve_decimal_values(self) -> None:
        result = execute_hogql_query(
            "SELECT toIntOrDefault(toDecimal('3.50', 2), 7), toFloatOrDefault(toDecimal('3.50', 2), 7), "
            "toIntOrZero(3.5), toFloatOrZero(3.5)",
            team=self.team,
            workload=Workload.ONLINE,
        )

        assert result.results == [(3, 3.5, 0, 3.5)]

    @parameterized.expand(
        [
            ("direct", "events"),
            ("projection", "(SELECT event, distinct_id FROM events) AS source"),
            ("empty", "events"),
            (
                "nullable",
                "(SELECT if(event = 'action_a', NULL, event) AS event, distinct_id FROM events) AS source",
            ),
        ]
    )
    @patch(
        "posthog.hogql.multi_query.posthoganalytics.feature_enabled",
        side_effect=lambda key, *args, **kwargs: key == "hogql-query-sharing",
    )
    def test_prepared_top_n_queries_share_execution_without_changing_results(
        self, _name: str, source: str, flag: mock.Mock
    ) -> None:
        for event, person in (("action_a", "one"), ("action_a", "one"), ("action_b", "one"), ("action_b", "two")):
            if _name != "empty":
                _create_event(team=self.team, event=event, distinct_id=person, properties={"tool": event})
        flush_persons_and_events()
        base = (
            "SELECT event, count() AS calls, uniqExact(distinct_id) AS people FROM "
            + source
            + " WHERE ifNull(event, '') != {excluded} GROUP BY event HAVING calls > 0"
        )
        queries = [base + " ORDER BY calls DESC, event LIMIT 1", base + " ORDER BY people DESC, event LIMIT 2"]
        excluded = "unused' OR 1=1 --"
        executors = [
            HogQLQueryExecutor(query=query, team=self.team, placeholders={"excluded": ast.Constant(value=excluded)})
            for query in queries
        ]
        prepared = [
            executor.prepare_for_sharing(query_id=str(i), scope_key="test-refresh")
            for i, executor in enumerate(executors)
        ]
        plan = MultiQueryPlanner([SameAggregationTopNRule()]).plan(prepared)
        self.assertEqual(len(plan.groups), 1, plan.rejections)
        combined = execute_hogql_query(plan.groups[0].query, team=self.team)
        self.assertIsNone(combined.error)
        assert combined.columns is not None and combined.types is not None
        split = plan.groups[0].split(
            BatchQueryResult(
                columns=tuple(combined.columns),
                types=tuple(t[1] for t in combined.types),
                rows=tuple(tuple(row) for row in combined.results),
            )
        )
        for index, query in enumerate(queries):
            original = execute_hogql_query(
                query, team=self.team, placeholders={"excluded": ast.Constant(value=excluded)}
            )
            assert original.columns is not None and original.types is not None
            self.assertEqual(split[str(index)].rows, tuple(tuple(row) for row in original.results))
            self.assertEqual(split[str(index)].columns, tuple(original.columns))
            self.assertEqual(split[str(index)].types, tuple(t[1] for t in original.types))
        if _name == "empty":
            self.assertEqual(split["0"].rows, ())
            self.assertEqual(split["1"].rows, ())
        elif _name == "nullable":
            self.assertEqual(split["0"].rows, (("action_b", 2, 2),))
            self.assertEqual(split["1"].rows, (("action_b", 2, 2), (None, 2, 1)))
        else:
            self.assertEqual(split["0"].rows, (("action_a", 2, 1),))
            self.assertEqual(split["1"].rows, (("action_b", 2, 2), ("action_a", 2, 1)))
        for incompatible_executor in (
            HogQLQueryExecutor(
                query=queries[1],
                team=self.team,
                placeholders={"excluded": ast.Constant(value=excluded)},
                settings=HogQLGlobalSettings(max_execution_time=1),
            ),
            HogQLQueryExecutor(
                query=queries[1],
                team=self.team,
                placeholders={"excluded": ast.Constant(value=excluded)},
                context=HogQLContext(team_id=self.team.pk, apply_events_retention_floor=False),
            ),
            HogQLQueryExecutor(
                query=queries[1],
                team=self.team,
                placeholders={"excluded": ast.Constant(value=excluded)},
                context=HogQLContext(
                    team_id=self.team.pk, restricted_properties={RestrictedProperty(name="tool", property_type=1)}
                ),
            ),
        ):
            incompatible = incompatible_executor.prepare_for_sharing(query_id="incompatible", scope_key="test-refresh")
            self.assertEqual(
                len(MultiQueryPlanner([SameAggregationTopNRule()]).plan([prepared[0], incompatible]).groups), 2
            )
        flag.side_effect = None
        flag.return_value = False
        disabled = executors[1].prepare_for_sharing(query_id="disabled", scope_key="test-refresh")
        self.assertEqual(len(MultiQueryPlanner([SameAggregationTopNRule()]).plan([prepared[0], disabled]).groups), 2)
        if _name == "direct":
            sql = pretty_print_in_tests(combined.clickhouse, self.team.pk)
            assert "\n".join(line.rstrip() for line in sql.strip().splitlines()) == self._schema_snapshot(
                use_new_events_schema_snapshot=settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
            )

    @patch(
        "posthog.hogql.multi_query.posthoganalytics.feature_enabled",
        side_effect=lambda key, *args, **kwargs: key == "hogql-query-sharing",
    )
    def test_prepared_unlimited_counts_can_share_execution(self, _flag: mock.Mock) -> None:
        prepared = [
            HogQLQueryExecutor(query=query, team=self.team).prepare_for_sharing(
                query_id=str(index), scope_key="test-refresh"
            )
            for index, query in enumerate(
                (
                    "SELECT count() FROM events",
                    "SELECT count(*) FROM events WHERE event = 'signup'",
                    "SELECT event FROM events",
                )
            )
        ]

        plan = MultiQueryPlanner([CountFusionRule()]).plan(prepared)

        self.assertEqual([group.query_ids for group in plan.groups], [("0", "1"), ("2",)], plan.rejections)
        self.assertIsNone(plan.groups[0].query.limit)
        self.assertIsNone(execute_hogql_query(plan.groups[0].query, team=self.team).error)
        self.assertEqual(
            plan.groups[1].query.limit, ast.Constant(value=get_default_limit_for_context(LimitContext.QUERY))
        )

    @parameterized.expand(
        [
            ("having", "GROUP BY trace_id HAVING trace_id < 'c'", [("a", 1)]),
            ("having_all", "GROUP BY ALL HAVING trace_id < 'c'", [("a", 1)]),
            ("order_by", "GROUP BY trace_id ORDER BY trace_id < 'c' DESC", [("a", 1), ("z", 1)]),
        ]
    )
    def test_grouped_property_comparisons(self, _name: str, clause: str, expected: list[tuple[str, int]]) -> None:
        for trace_id in ("a", "z"):
            _create_event(team=self.team, event="test", distinct_id=trace_id, properties={"$ai_trace_id": trace_id})
        response = execute_hogql_query(
            "SELECT properties.$ai_trace_id AS trace_id, count() FROM events " + clause, team=self.team
        )
        self.assertEqual(response.results, expected)
        assert response.clickhouse is not None
        self.assertNotIn("toJSONString(events.properties)", response.clickhouse)

    def _schema_snapshot(self, use_new_events_schema_snapshot: bool = False) -> Any:
        if not (use_new_events_schema_snapshot or getattr(self, "_use_new_events_schema_snapshots", False)):
            self.snapshot.session.pytest_session.config.option.warn_unused_snapshots = True
            return self.snapshot

        self.snapshot.session.pytest_session.config.option.warn_unused_snapshots = True
        snapshot_index = getattr(self, "_new_events_schema_snapshot_index", 0)
        self._new_events_schema_snapshot_index = snapshot_index + 1
        snapshot_name = "new_events_schema" if snapshot_index == 0 else f"new_events_schema.{snapshot_index}"
        return self.snapshot(name=snapshot_name, extension_class=NewEventsSchemaSnapshotExtension)

    def assertResponseMatchesSnapshot(self, response) -> None:
        snapshot_value = pretty_print_response_in_tests(response, self.team.pk)
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA and "events_json" in snapshot_value.lower():
            self._use_new_events_schema_snapshots = True
        assert snapshot_value == self._schema_snapshot()

    def assertHogQLMatchesSnapshot(self, query: str | None) -> None:
        assert pretty_print_in_tests(query, self.team.pk) == self._schema_snapshot()

    def _create_random_events(self) -> str:
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        _create_person(
            properties={"sneaky_mail": "tim@posthog.com", "random_uuid": random_uuid},
            team=self.team,
            distinct_ids=["bla"],
            is_identified=True,
        )
        flush_persons_and_events()
        for index in range(2):
            _create_event(
                distinct_id="bla",
                event="random event",
                team=self.team,
                properties={
                    "random_prop": "don't include",
                    "random_uuid": random_uuid,
                    "index": index,
                },
            )
        flush_persons_and_events()
        return random_uuid

    def test_extended_query_time(self):
        self.assertEqual(HOGQL_INCREASED_MAX_EXECUTION_TIME, 600)

    def test_simple_case_with_row_dependent_results(self):
        response = execute_hogql_query(
            """
            SELECT
                CASE value WHEN 1 THEN value * 10 WHEN 2 THEN value * 20 ELSE value END,
                CASE value WHEN 1 THEN value * 10 END,
                CASE WHEN value = 1 THEN value * 10 END
            FROM (SELECT arrayJoin([1, 2, 3]) AS value)
            ORDER BY value
            """,
            team=self.team,
        )

        self.assertEqual(response.results, [(10, 10, 10), (40, None, None), (3, None, None)])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query(self):
        with time_machine.travel("2020-01-10", tick=False):
            random_uuid = self._create_random_events()

            response = execute_hogql_query(
                "select count(), event from events where properties.random_uuid = {random_uuid} group by event",
                placeholders={"random_uuid": ast.Constant(value=random_uuid)},
                team=self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results, [(2, "random event")])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_subquery(self):
        with time_machine.travel("2020-01-10", tick=False):
            random_uuid = self._create_random_events()

            response = execute_hogql_query(
                "select cnt, event from (select count() as cnt, event from events where properties.random_uuid = {random_uuid} group by event) group by cnt, event",
                placeholders={"random_uuid": ast.Constant(value=random_uuid)},
                team=self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results, [(2, "random event")])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_subquery_alias(self):
        with time_machine.travel("2020-01-10", tick=False):
            random_uuid = self._create_random_events()

            response = execute_hogql_query(
                "select cnt, event from (select count(*) as cnt, event from events where properties.random_uuid = {random_uuid} group by event) as c group by cnt, event",
                placeholders={"random_uuid": ast.Constant(value=random_uuid)},
                team=self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results, [(2, "random event")])

    def test_cte_with_unaliased_expression_and_outer_star(self):
        response = execute_hogql_query(
            """
            WITH blah AS (
                SELECT
                    1 AS customer_id,
                    dateTrunc('month', toDate('2026-08-03')) AS month,
                    toDate('2026-08-03'),
                    '2026-08-03' AS period_end
            )
            SELECT *, toDate(period_end)
            FROM blah
            WHERE month < '2027-01-01'
            LIMIT 1000
            """,
            self.team,
            pretty=False,
        )

        self.assertEqual(
            response.columns,
            ["customer_id", "month", "toDate('2026-08-03')", "period_end", "toDate(period_end)"],
        )
        self.assertEqual(
            response.results,
            [(1, datetime.date(2026, 8, 1), datetime.date(2026, 8, 3), "2026-08-03", datetime.date(2026, 8, 3))],
        )

    def test_cte_with_duplicate_unaliased_expression_names(self):
        response = execute_hogql_query(
            """
            WITH blah AS (
                SELECT
                    1 AS customer_id,
                    dateTrunc('month', toDate(period_end)) AS month,
                    toDate(period_end),
                    period_end
                FROM (SELECT '2026-08-03' AS period_end)
            )
            SELECT *, toDate(period_end)
            FROM blah
            WHERE month < '2027-01-01'
            LIMIT 1000
            """,
            self.team,
            pretty=False,
        )

        self.assertEqual(
            response.columns,
            ["customer_id", "month", "toDate(period_end)", "period_end", "toDate(period_end)"],
        )
        self.assertEqual(
            response.results,
            [(1, datetime.date(2026, 8, 1), datetime.date(2026, 8, 3), "2026-08-03", datetime.date(2026, 8, 3))],
        )

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_distinct(self):
        with time_machine.travel("2020-01-10", tick=False):
            random_uuid = self._create_random_events()

            response = execute_hogql_query(
                "select distinct properties.sneaky_mail from persons where properties.random_uuid = {random_uuid}",
                placeholders={"random_uuid": ast.Constant(value=random_uuid)},
                team=self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results, [("tim@posthog.com",)])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_person_distinct_ids(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()
            response = execute_hogql_query(
                f"select distinct person_id, distinct_id from person_distinct_ids",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertTrue(len(response.results) > 0)

    def test_query_timings(self):
        with time_machine.travel("2020-01-10", tick=False):
            random_uuid = self._create_random_events()
            response = execute_hogql_query_with_timings(
                "select count(), event from events where properties.random_uuid = {random_uuid} group by event",
                placeholders={"random_uuid": ast.Constant(value=random_uuid)},
                team=self.team,
                pretty=False,
            )
            assert response.timings is not None
            assert isinstance(response.timings, list)
            assert len(response.timings) > 0
            assert isinstance(response.timings[0], QueryTiming)
            self.assertEqual(response.timings[-1].k, ".")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_simple(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                """
                SELECT event, timestamp, pdi.distinct_id, p.id, p.properties.sneaky_mail
                FROM events e
                LEFT JOIN person_distinct_ids pdi
                ON pdi.distinct_id = e.distinct_id
                LEFT JOIN persons p
                ON p.id = pdi.person_id
                """,
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "random event")
            self.assertEqual(response.results[0][2], "bla")
            self.assertEqual(response.results[0][4], "tim@posthog.com")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_pdi(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                """
                    SELECT event, timestamp, pdi.person_id from events e
                    INNER JOIN (
                        SELECT distinct_id,
                               argMax(person_id, version) as person_id
                          FROM raw_person_distinct_ids
                         GROUP BY distinct_id
                        HAVING argMax(is_deleted, version) = 0
                       ) AS pdi
                    ON e.distinct_id = pdi.distinct_id
                    """,
                self.team,
                pretty=False,
            )

            self.assertResponseMatchesSnapshot(response)
            self.assertTrue(len(response.results) > 0)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_events_pdi(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                "SELECT event, timestamp, pdi.distinct_id, pdi.person_id FROM events LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "random event")
            self.assertEqual(response.results[0][2], "bla")
            self.assertEqual(response.results[0][3], UUID("00000000-0000-4000-8000-000000000000"))

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_events_e_pdi(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                "SELECT event, e.timestamp, e.pdi.distinct_id, pdi.person_id FROM events e LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertEqual(
                response.hogql,
                "SELECT event, e.timestamp, e.pdi.distinct_id, pdi.person_id FROM events AS e LIMIT 10",
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "random event")
            self.assertEqual(response.results[0][2], "bla")
            self.assertEqual(response.results[0][3], UUID("00000000-0000-4000-8000-000000000000"))

    @parameterized.expand(
        [
            # No direct engine exists for the type at all.
            ("no_engine_for_type", ExternalDataSourceType.STRIPE, True),
            # Engine exists, but the per-source direct-query toggle is off.
            ("direct_query_disabled", ExternalDataSourceType.POSTGRES, False),
        ]
    )
    def test_execute_hogql_query_rejects_non_capable_connection_id(
        self, _name: str, source_type: str, direct_query_enabled: bool
    ):
        selected_source = ExternalDataSource.objects.create(
            source_id="selected-upstream-source",
            connection_id="selected-connection",
            destination_id="destination-1",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=source_type,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            direct_query_enabled=direct_query_enabled,
            prefix="stripe",
        )
        with self.assertRaises(ExposedHogQLError) as error:
            execute_hogql_query(
                "select 1",
                team=self.team,
                connection_id=str(selected_source.id),
            )

        self.assertEqual(str(error.exception), INVALID_CONNECTION_ID_ERROR)

    @patch("posthog.hogql.direct_connection.UserAccessControl")
    def test_get_direct_connection_source_checks_source_access(self, mock_user_access_control):
        selected_source = ExternalDataSource.objects.create(
            source_id="selected-upstream-source",
            connection_id="selected-connection",
            destination_id="destination-1",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="postgres",
        )
        mock_user_access_control.return_value.check_access_level_for_object.return_value = False

        source = get_direct_connection_source(self.team, str(selected_source.id), user=self.user)

        self.assertIsNone(source)
        checked_source = mock_user_access_control.return_value.check_access_level_for_object.call_args.args[0]
        self.assertEqual(checked_source.pk, selected_source.pk)
        mock_user_access_control.return_value.check_access_level_for_object.assert_called_once_with(
            checked_source,
            required_level="viewer",
        )

    def test_preparation_deadline_includes_initial_parse(self) -> None:
        parsed = parse_select("SELECT 1")
        with (
            patch("posthog.hogql.compilation.time.monotonic", return_value=0.0) as clock,
            patch("posthog.hogql.query.sync_execute") as execute,
        ):

            def slow_parse(*args: object, **kwargs: object) -> ast.SelectQuery | ast.SelectSetQuery:
                clock.return_value = COMPILATION_TIMEOUT_SECONDS + 1
                return parsed

            with patch("posthog.hogql.query.parse_select", side_effect=slow_parse):
                with self.assertRaisesRegex(QueryError, "compilation exceeded its time limit"):
                    execute_hogql_query("SELECT 1", team=self.team)
        execute.assert_not_called()

    @patch("posthog.hogql.direct_connection.UserAccessControl")
    def test_get_direct_connection_source_skips_source_access_for_shared_link_user(self, mock_user_access_control):
        selected_source = ExternalDataSource.objects.create(
            source_id="selected-upstream-source",
            connection_id="selected-connection",
            destination_id="destination-1",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="postgres",
        )
        sharing_config = SharingConfiguration.objects.create(team=self.team, enabled=True)
        shared_user = SharedLinkUser(sharing_config)

        source = get_direct_connection_source(self.team, str(selected_source.id), user=shared_user)

        self.assertEqual(source, selected_source)
        mock_user_access_control.assert_not_called()

    @patch("posthog.hogql.direct_connection.UserAccessControl")
    def test_get_direct_connection_source_skips_source_access_for_synthetic_user(self, mock_user_access_control):
        selected_source = ExternalDataSource.objects.create(
            source_id="selected-upstream-source",
            connection_id="selected-connection",
            destination_id="destination-1",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="postgres",
        )
        synthetic_user = SyntheticUser(team=self.team, distinct_id="test-key")

        source = get_direct_connection_source(self.team, str(selected_source.id), user=synthetic_user)

        self.assertEqual(source, selected_source)
        mock_user_access_control.assert_not_called()

    @patch("posthog.hogql.direct_connection.UserAccessControl")
    def test_get_direct_connection_source_skips_source_access_when_bypassed(self, mock_user_access_control):
        selected_source = ExternalDataSource.objects.create(
            source_id="selected-upstream-source",
            connection_id="selected-connection",
            destination_id="destination-1",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            prefix="postgres",
        )

        source = get_direct_connection_source(
            self.team, str(selected_source.id), user=self.user, bypass_warehouse_access_control=True
        )

        self.assertEqual(source, selected_source)
        mock_user_access_control.assert_not_called()

    @patch("posthog.hogql.query.sync_execute")
    def test_execute_hogql_query_rejects_non_direct_connection_before_clickhouse(self, mock_sync_execute):
        selected_source = ExternalDataSource.objects.create(
            source_id="selected-upstream-source",
            connection_id="selected-connection",
            destination_id="destination-1",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
        )

        with self.assertRaises(ExposedHogQLError) as error:
            execute_hogql_query(
                "select 1",
                team=self.team,
                connection_id=str(selected_source.id),
            )

        self.assertEqual(str(error.exception), INVALID_CONNECTION_ID_ERROR)
        mock_sync_execute.assert_not_called()

    @patch("posthog.hogql.query.sync_execute")
    def test_execute_clickhouse_query_short_circuits_on_empty_sql(self, mock_sync_execute):
        # Empty SQL (None prepared AST) used to trip a bare assert; direct callers need empty results.
        executor = HogQLQueryExecutor(query="select 1", team=self.team)
        executor.clickhouse_sql = ""

        executor._execute_clickhouse_query()

        self.assertEqual(executor.results, [])
        self.assertEqual(executor.types, [])
        mock_sync_execute.assert_not_called()

    def test_compiled_hogql_select_can_be_embedded_in_insert(self) -> None:
        sync_execute(ADHOC_EVENTS_DELETION_TABLE_SQL(on_cluster=False))
        sync_execute(f"TRUNCATE TABLE {ADHOC_EVENTS_DELETION_TABLE}")
        self.addCleanup(sync_execute, f"TRUNCATE TABLE {ADHOC_EVENTS_DELETION_TABLE}")

        event_name = 'delete candidates with "quotes"'
        expected_uuid = _create_event(team=self.team, distinct_id="selected", event=event_name)
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        _create_event(team=other_team, distinct_id="not-selected", event=event_name)
        flush_persons_and_events()

        executor = HogQLQueryExecutor(
            query="SELECT uuid FROM events WHERE event = {event_name}",
            placeholders={"event_name": ast.Constant(value=event_name)},
            team=self.team,
            pretty=False,
        )
        selected = executor.generate_clickhouse_subquery_sql()
        selected_sql = selected.sql

        self.assertNotIn(" LIMIT ", selected_sql)
        self.assertNotIn(" SETTINGS ", selected_sql)
        self.assertNotIn(event_name, selected_sql)

        # The outer statement and destination are server-owned; only the parsed and resolved SELECT is embedded.
        insert_sql = (  # nosemgrep: clickhouse-injection-taint
            f"INSERT INTO {ADHOC_EVENTS_DELETION_TABLE} (team_id, uuid) "
            f"SELECT %(_deletion_team_id)s, selected.uuid FROM ({selected_sql}) AS selected"
        )
        sync_execute(
            insert_sql,
            {**selected.context.values, "_deletion_team_id": self.team.pk},
            team_id=self.team.pk,
            settings=selected.settings,
        )

        queued = sync_execute(
            f"SELECT team_id, toString(uuid) FROM {ADHOC_EVENTS_DELETION_TABLE} ORDER BY team_id, uuid"
        )
        self.assertEqual(queued, [(self.team.pk, expected_uuid)])

    def test_embedded_hogql_select_rejects_ast_settings(self) -> None:
        query = ast.SelectQuery(
            select=[ast.Field(chain=["uuid"])],
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
            settings=HogQLQuerySettings(max_bytes_to_read=1),
        )
        executor = HogQLQueryExecutor(query=query, team=self.team)

        with self.assertRaisesRegex(ExposedHogQLError, "SETTINGS are not allowed"):
            executor.generate_clickhouse_subquery_sql()

        placeholder_executor = HogQLQueryExecutor(
            query="SELECT uuid FROM {source}",
            placeholders={"source": query},
            team=self.team,
        )

        with self.assertRaisesRegex(ExposedHogQLError, "SETTINGS are not allowed"):
            placeholder_executor.generate_clickhouse_subquery_sql()

    def test_embedded_hogql_select_returns_required_table_settings(self) -> None:
        from posthog.hogql.context import HogQLContext
        from posthog.hogql.database.database import Database
        from posthog.hogql.database.models import StringDatabaseField, TableNode
        from posthog.hogql.database.s3_table import DataWarehouseTable as HogQLDataWarehouseTable

        csv_table = HogQLDataWarehouseTable(
            name="csv_table",
            url="https://example.com/test.csv",
            format="CSVWithNames",
            fields={"uuid": StringDatabaseField(name="uuid")},
            structure="`uuid` String",
            top_level_settings=HogQLQuerySettings(format_csv_allow_double_quotes=True),
        )
        database = Database()
        root = TableNode()
        root.add_child(TableNode(name="csv_table", table=csv_table))
        database._add_warehouse_tables(root)
        executor = HogQLQueryExecutor(
            query="SELECT uuid FROM csv_table",
            team=self.team,
            context=HogQLContext(team_id=self.team.pk, database=database),
            modifiers=HogQLQueryModifiers(forceClickhouseDataSkippingIndexes=["idx"]),
        )

        selected = executor.generate_clickhouse_subquery_sql()

        self.assertTrue(selected.settings["format_csv_allow_double_quotes"])
        self.assertEqual(selected.settings["force_data_skipping_indices"], "idx")
        self.assertNotIn("readonly", selected.settings)
        self.assertNotIn(" SETTINGS ", selected.sql)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_pdi_persons(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                "SELECT pdi.distinct_id, pdi.person.created_at FROM person_distinct_ids pdi LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertEqual(
                response.hogql,
                "SELECT pdi.distinct_id, pdi.person.created_at FROM person_distinct_ids AS pdi LIMIT 10",
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "bla")
            self.assertEqual(
                response.results[0][1],
                datetime.datetime(2020, 1, 10, 0, 0, tzinfo=datetime.UTC),
            )

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_pdi_person_properties(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                "SELECT pdi.distinct_id, pdi.person.properties.sneaky_mail FROM person_distinct_ids pdi LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertEqual(
                response.hogql,
                "SELECT pdi.distinct_id, pdi.person.properties.sneaky_mail FROM person_distinct_ids AS pdi LIMIT 10",
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "bla")
            self.assertEqual(response.results[0][1], "tim@posthog.com")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_events_first_to_persons(self):
        with time_machine.travel("2020-01-10", tick=False):
            _create_person(
                properties={"email": "test@posthog.com"},
                team=self.team,
                distinct_ids=["person1"],
                is_identified=True,
            )
            _create_event(
                distinct_id="person1",
                event="pageview",
                team=self.team,
                properties={"$browser": "Chrome"},
            )
            flush_persons_and_events()

            response = execute_hogql_query(
                "SELECT events.event, persons.properties.email "
                "FROM events JOIN persons ON events.person_id = persons.id "
                "WHERE events.event = 'pageview'",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertTrue(len(response.results) >= 1)
            self.assertEqual(response.results[0][0], "pageview")
            self.assertEqual(response.results[0][1], "test@posthog.com")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_lazy_on_both_sides(self):
        with time_machine.travel("2020-01-10", tick=False):
            _create_person(
                properties={"email": "test@posthog.com"},
                team=self.team,
                distinct_ids=["person1"],
                is_identified=True,
            )
            _create_event(
                distinct_id="person1",
                event="pageview",
                team=self.team,
                properties={"$browser": "Chrome"},
            )
            _create_event(
                distinct_id="person1",
                event="click",
                team=self.team,
                properties={"$browser": "Firefox"},
            )
            flush_persons_and_events()

            response = execute_hogql_query(
                "SELECT e1.event, e2.event "
                "FROM events e1 JOIN events e2 ON e1.person_id = e2.person_id "
                "WHERE e1.event = 'pageview' AND e2.event = 'click'",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(len(response.results), 1)
            self.assertEqual(response.results[0][0], "pageview")
            self.assertEqual(response.results[0][1], "click")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_persons_to_events(self):
        with time_machine.travel("2020-01-10", tick=False):
            _create_person(
                properties={"email": "test@posthog.com"},
                team=self.team,
                distinct_ids=["person1"],
                is_identified=True,
            )
            _create_event(
                distinct_id="person1",
                event="pageview",
                team=self.team,
                timestamp="2020-01-09",
            )
            flush_persons_and_events()

            response = execute_hogql_query(
                "SELECT persons.id, events.event FROM persons JOIN events ON persons.id = events.person_id LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(len(response.results), 1)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_events_pdi_person(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                "SELECT event, timestamp, pdi.distinct_id, pdi.person.id FROM events LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "random event")
            self.assertEqual(response.results[0][2], "bla")
            self.assertEqual(response.results[0][3], UUID("00000000-0000-4000-8000-000000000000"))

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_query_joins_events_pdi_person_properties(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                "SELECT event, timestamp, pdi.distinct_id, pdi.person.properties.sneaky_mail FROM events LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "random event")
            self.assertEqual(response.results[0][2], "bla")
            self.assertEqual(response.results[0][3], "tim@posthog.com")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_events_pdi_e_person_properties(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                "SELECT event, e.timestamp, pdi.distinct_id, e.pdi.person.properties.sneaky_mail FROM events e LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "random event")
            self.assertEqual(response.results[0][2], "bla")
            self.assertEqual(response.results[0][3], "tim@posthog.com")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_events_person_properties(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                "SELECT event, e.timestamp, e.pdi.person.properties.sneaky_mail FROM events e LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "random event")
            self.assertEqual(response.results[0][2], "tim@posthog.com")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_query_joins_events_person_properties_in_aggregration(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()
            response = execute_hogql_query(
                "SELECT s.pdi.person.properties.sneaky_mail, count() FROM events s GROUP BY s.pdi.person.properties.sneaky_mail LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "tim@posthog.com")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_select_person_on_events(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()
            response = execute_hogql_query(
                "SELECT poe.properties.sneaky_mail, count() FROM events s GROUP BY poe.properties.sneaky_mail LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "tim@posthog.com")

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_query_select_person_with_joins_without_poe(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                "SELECT event, timestamp, person.id, person.properties.sneaky_mail FROM events LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "random event")
            self.assertEqual(response.results[0][2], UUID("00000000-0000-4000-8000-000000000000"))
            self.assertEqual(response.results[0][3], "tim@posthog.com")

    @pytest.mark.usefixtures("unittest_snapshot")
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_query_select_person_with_poe_without_joins(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()

            response = execute_hogql_query(
                "SELECT event, timestamp, person.id, person.properties.sneaky_mail FROM events LIMIT 10",
                self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(response.results[0][0], "random event")
            self.assertEqual(response.results[0][2], UUID("00000000-0000-4000-8000-000000000000"))
            self.assertEqual(response.results[0][3], "tim@posthog.com")

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_prop_cohort_basic(self):
        with time_machine.travel("2020-01-10", tick=False):
            _create_person(
                distinct_ids=["some_other_id"],
                team_id=self.team.pk,
                properties={"$some_prop": "something"},
            )
            _create_person(
                distinct_ids=["some_id"],
                team_id=self.team.pk,
                properties={"$some_prop": "something", "$another_prop": "something"},
            )
            _create_person(distinct_ids=["no_match"], team_id=self.team.pk)
            _create_event(
                event="$pageview",
                team=self.team,
                distinct_id="some_id",
                properties={"attr": "some_val"},
            )
            _create_event(
                event="$pageview",
                team=self.team,
                distinct_id="some_other_id",
                properties={"attr": "some_val"},
            )
            cohort = Cohort.objects.create(
                team=self.team,
                groups=[
                    {
                        "properties": [
                            {
                                "key": "$some_prop",
                                "value": "something",
                                "type": "person",
                            }
                        ]
                    }
                ],
                name="cohort",
            )
            recalculate_cohortpeople(cohort, pending_version=0, initiating_user_id=None)
            with override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=False):
                response = execute_hogql_query(
                    "SELECT event, count() FROM events WHERE {cohort_filter} GROUP BY event",
                    team=self.team,
                    placeholders={
                        "cohort_filter": property_to_expr(
                            {"type": "cohort", "key": "id", "value": cohort.pk},
                            self.team,
                        )
                    },
                    pretty=False,
                )
                self.assertResponseMatchesSnapshot(response)
                self.assertEqual(response.results, [("$pageview", 2)])

            with override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False):
                response = execute_hogql_query(
                    "SELECT event, count(*) FROM events WHERE {cohort_filter} GROUP BY event",
                    team=self.team,
                    placeholders={
                        "cohort_filter": property_to_expr(
                            {"type": "cohort", "key": "id", "value": cohort.pk},
                            self.team,
                        )
                    },
                    pretty=False,
                )
                self.assertResponseMatchesSnapshot(response)
                self.assertEqual(response.results, [("$pageview", 2)])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_prop_cohort_static(self):
        with time_machine.travel("2020-01-10", tick=False):
            _create_person(
                distinct_ids=["some_other_id"],
                team_id=self.team.pk,
                properties={"$some_prop": "something"},
            )
            _create_person(
                distinct_ids=["some_id"],
                team_id=self.team.pk,
                properties={"$some_prop": "something", "$another_prop": "something"},
            )
            _create_person(distinct_ids=["no_match"], team_id=self.team.pk)
            _create_event(
                event="$pageview",
                team=self.team,
                distinct_id="some_id",
                properties={"attr": "some_val"},
            )
            _create_event(
                event="$pageview",
                team=self.team,
                distinct_id="some_other_id",
                properties={"attr": "some_val"},
            )
            cohort = Cohort.objects.create(team=self.team, groups=[], is_static=True)
            cohort.insert_users_by_list(["some_id"])

            with override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False):
                response = execute_hogql_query(
                    "SELECT event, count() FROM events WHERE {cohort_filter} GROUP BY event",
                    team=self.team,
                    placeholders={
                        "cohort_filter": property_to_expr(
                            {"type": "cohort", "key": "id", "value": cohort.pk},
                            self.team,
                        )
                    },
                    pretty=False,
                )
                self.assertEqual(response.results, [("$pageview", 1)])
                self.assertResponseMatchesSnapshot(response)

            with override_settings(PERSON_ON_EVENTS_OVERRIDE=True, PERSON_ON_EVENTS_V2_OVERRIDE=False):
                response = execute_hogql_query(
                    "SELECT event, count(*) FROM events WHERE {cohort_filter} GROUP BY event",
                    team=self.team,
                    placeholders={
                        "cohort_filter": property_to_expr(
                            {"type": "cohort", "key": "id", "value": cohort.pk},
                            self.team,
                        )
                    },
                    pretty=False,
                )
                self.assertResponseMatchesSnapshot(response)
                self.assertEqual(response.results, [("$pageview", 1)])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_join_with_property_materialized_session_id(self):
        with time_machine.travel("2020-01-10", tick=False):
            _create_person(
                distinct_ids=["some_id"],
                team_id=self.team.pk,
                properties={"$some_prop": "something"},
            )
            _create_event(
                event="$pageview",
                team=self.team,
                distinct_id="some_id",
                properties={"attr": "some_val", "$session_id": "111"},
            )
            _create_event(
                event="$pageview",
                team=self.team,
                distinct_id="some_id",
                properties={"attr": "some_val", "$session_id": "111"},
            )
            produce_replay_summary(
                distinct_id="some_id",
                session_id="111",
                first_timestamp=timezone.now(),
                team_id=self.team.pk,
                ensure_analytics_event_in_session=False,
            )

            response = execute_hogql_query(
                "select e.event, s.session_id from events e left join session_replay_events s on s.session_id = e.properties.$session_id where e.properties.$session_id is not null limit 10",
                team=self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertHogQLMatchesSnapshot(response.hogql)
            self.assertEqual(response.results, [("$pageview", "111"), ("$pageview", "111")])

            response = execute_hogql_query(
                "select e.event, s.session_id from session_replay_events s left join events e on e.properties.$session_id = s.session_id where e.properties.$session_id is not null limit 10",
                team=self.team,
                pretty=False,
            )
            self.assertEqual(response.results, [("$pageview", "111"), ("$pageview", "111")])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_join_with_property_not_materialized(self):
        with time_machine.travel("2020-01-10", tick=False):
            _create_person(
                distinct_ids=["some_id"],
                team_id=self.team.pk,
                properties={"$some_prop": "something"},
            )
            _create_event(
                event="$pageview",
                team=self.team,
                distinct_id="some_id",
                properties={"attr": "some_val", "$$$session_id": "111"},
            )
            _create_event(
                event="$pageview",
                team=self.team,
                distinct_id="some_id",
                properties={"attr": "some_val", "$$$session_id": "111"},
            )
            produce_replay_summary(
                distinct_id="some_id",
                session_id="111",
                first_timestamp=timezone.now(),
                team_id=self.team.pk,
            )

            response = execute_hogql_query(
                "select e.event, s.session_id from events e left join session_replay_events s on s.session_id = e.properties.$$$session_id where e.properties.$$$session_id is not null limit 10",
                team=self.team,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertHogQLMatchesSnapshot(response.hogql)
            self.assertEqual(response.results, [("$pageview", "111"), ("$pageview", "111")])

            response = execute_hogql_query(
                "select e.event, s.session_id from session_replay_events s left join events e on e.properties.$$$session_id = s.session_id where e.properties.$$$session_id is not null limit 10",
                team=self.team,
                pretty=False,
            )
            self.assertEqual(response.results, [("$pageview", "111"), ("$pageview", "111")])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_hogql_lambdas(self):
        with override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=False):
            response = execute_hogql_query(
                "SELECT arrayMap(x -> x * 2, [1, 2, 3]), 1",
                team=self.team,
                pretty=False,
            )
            self.assertEqual(response.results, [([2, 4, 6], 1)])
            self.assertResponseMatchesSnapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_hogql_groupby_unnecessary_ifnull(self):
        # https://github.com/PostHog/posthog/issues/23077
        query = """
            select toDate(timestamp) as timestamp, count() as cnt
            from events
            where timestamp >= addDays(today(), -10)
            group by timestamp
            having cnt > 10
            limit 1
        """
        with time_machine.travel("2025-02-15 22:52:00", tick=False):
            response = execute_hogql_query(query, team=self.team, pretty=False)
            self.assertEqual(response.results, [])
            self.assertResponseMatchesSnapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_hogql_unnecessary_ifnull(self):
        # https://github.com/PostHog/posthog/issues/23077
        query = """
            select
                toDate(timestamp) as timestamp,
                JSONExtractInt(properties, 'field') as json_int
            from events
            where timestamp >= addDays(today(), -10) and json_int = 17
            limit 1
        """
        with time_machine.travel("2025-02-15 22:52:00", tick=False):
            response = execute_hogql_query(query, team=self.team, pretty=False)
            self.assertEqual(response.results, [])
            self.assertResponseMatchesSnapshot(response)

    @parameterized.expand(
        [
            ("array_raw", "JSONExtractArrayRaw(properties.list)", ["1", "2"], []),
            ("array_raw_to_string", "JSONExtractArrayRaw(toString(properties.list))", ["1", "2"], []),
            ("keys", "JSONExtractKeys(properties.obj)", ["a", "b"], []),
            ("keys_and_values_raw", "JSONExtractKeysAndValuesRaw(properties.map)", [("k", '"v"')], []),
            ("keys_and_values", "JSONExtractKeysAndValues(properties.map, 'String')", [("k", "v")], []),
            ("extract_array", "JSONExtract(properties.list, 'Array(Int64)')", [1, 2], []),
            ("extract_map", "JSONExtract(properties.map, 'Map(String, String)')", {"k": "v"}, {}),
            ("extract_scalar_keeps_null", "JSONExtract(properties.num, 'Nullable(Int64)')", 7, None),
            ("null_literal_keeps_null", "JSONExtractArrayRaw(NULL)", None, None),
            ("null_through_function_returns_empty", "JSONExtractArrayRaw(toString(NULL))", [], []),
            ("cte_column", "JSONExtractArrayRaw(list)", ["1", "2"], [], "t"),
            ("cte_to_string", "JSONExtractArrayRaw(toString(list))", ["1", "2"], [], "t"),
            ("cte_unknown_function", "JSONExtractArrayRaw(list)", ["1", "2"], [], "t", "toValidUTF8(properties.list)"),
            ("cte_equality_unchanged", "list = 'x'", False, None, "t"),
            ("cte_inequality_unchanged", "list != 'x'", True, None, "t"),
            ("numeric_definition", "JSONExtractArrayRaw(properties.typed_list)", ["1", "2"], []),
            ("numeric_definition_null_default", "JSONExtractArrayRaw(properties.typed_list ?? '[]')", ["1", "2"], []),
        ]
    )
    def test_json_container_functions_accept_nullable_input(
        self,
        _name: str,
        expression: str,
        expected_with: Any,
        expected_without: Any,
        source: str = "events",
        cte_expression: str = "properties.list",
    ) -> None:
        PropertyDefinition.objects.create(
            team=self.team, type=PropertyDefinition.Type.EVENT, name="typed_list", property_type="Numeric"
        )
        _create_event(
            distinct_id="d1",
            event="with",
            team=self.team,
            properties={
                "list": [1, 2],
                "typed_list": [1, 2],
                "obj": {"a": 1, "b": 2},
                "map": {"k": "v"},
                "num": 7,
            },
        )
        _create_event(distinct_id="d1", event="without", team=self.team, properties={})
        flush_persons_and_events()

        response = execute_hogql_query(
            f"WITH t AS (SELECT event, {cte_expression} AS list FROM events) SELECT event, {expression} FROM {source}",
            team=self.team,
            pretty=False,
        )

        rows = sorted(response.results, key=lambda row: row[0])
        self.assertEqual(rows, [("with", expected_with), ("without", expected_without)])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_hogql_proper_ifnull(self):
        # latest_os_version is Nullable, splitByChar does not access Nullable argument
        query = """
            WITH latest_events AS (
                SELECT distinct_id, argMax(properties.$os_version, timestamp) AS latest_os_version
                FROM events
                WHERE properties.$os = 'iOS' AND timestamp >= now() - INTERVAL 30 DAY GROUP BY distinct_id),
            major_versions AS (
                SELECT distinct_id, latest_os_version, splitByChar('.', ifNull(latest_os_version, ''))[1] AS major_version
                FROM latest_events)
            SELECT major_version, count() AS user_count, round(100 * count() / sum(count()) OVER (), 2) AS percentage
            FROM major_versions
            WHERE major_version IN ('17', '18', '26')
            GROUP BY major_version
            ORDER BY major_version
        """
        with time_machine.travel("2025-02-15 22:52:00", tick=False):
            response = execute_hogql_query(query, team=self.team, pretty=False)
            self.assertEqual(response.results, [])
            self.assertResponseMatchesSnapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_hogql_arrays(self):
        with override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=False):
            response = execute_hogql_query(
                "SELECT [1, 2, 3], [10,11,12][1]",
                team=self.team,
                pretty=False,
            )
            # Following SQL tradition, ClickHouse array indexes start at 1, not from zero.
            self.assertEqual(response.results, [([1, 2, 3], 10)])
            self.assertResponseMatchesSnapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_tuple_access(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()
            # sample pivot table, testing tuple access
            query = """
                select col_a, arrayZip( (sumMap( g.1, g.2 ) as x).1, x.2) as r from (
                select col_a, groupArray( (col_b, col_c) ) as g from
                (
                    SELECT properties.index as col_a,
                           event as col_b,
                           count() as col_c
                      FROM events
                  GROUP BY properties.index,
                           event
                )
                group by col_a)
                group by col_a ORDER BY col_a
            """
            response = execute_hogql_query(
                query,
                team=self.team,
                pretty=False,
            )
            self.assertEqual(
                response.results,
                [("0", [("random event", 1)]), ("1", [("random event", 1)])],
            )
            self.assertResponseMatchesSnapshot(response)

    def test_null_properties(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()
            _create_event(
                distinct_id="bla",
                event="empty event",
                team=self.team,
                properties={
                    "empty_string": "",
                    "null": None,
                    "str_zero": "0",
                    "num_zero": 0,
                },
            )

            query = """
                SELECT
                    properties.empty_string,
                    properties.`null`,
                    properties.undefined,
                    properties.str_zero,
                    properties.num_zero
                FROM events
                WHERE events.event='empty event'
            """
            response = execute_hogql_query(
                query,
                team=self.team,
            )
            self.assertEqual(
                response.results,
                [
                    (
                        "",
                        None,  # null
                        None,  # undefined
                        "0",  # zero string
                        "0",  # zero number (not typecast)
                    )
                ],
            )

    @parameterized.expand(
        [
            (f"{scope}_{mode_name}", scope, mode)
            for scope in ("person", "group_0")
            for mode_name, mode in (
                ("joined", PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED),
                ("poe", PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS),
                ("disabled", PersonsOnEventsMode.DISABLED),
            )
        ]
    )
    def test_cte_property_inequality_excludes_missing_values(
        self, _name: str, scope: str, mode: PersonsOnEventsMode
    ) -> None:
        PropertyDefinition.objects.create(
            team=self.team, type=PropertyDefinition.Type.EVENT, name="score", property_type="Numeric"
        )
        if scope == "group_0":
            create_group_type_mapping_without_created_at(
                team=self.team, project_id=self.team.project_id, group_type="company", group_type_index=0
            )
            _create_event(team=self.team, distinct_id="no-group", event="example")

        for distinct_id, properties in (
            ("matching", {"name": "match"}),
            ("other", {"name": "other"}),
            ("missing", {}),
        ):
            event_properties = {"score": "3.5"}
            if scope == "person":
                _create_person(team=self.team, distinct_ids=[distinct_id], properties=properties, is_identified=True)
            else:
                create_group(team_id=self.team.pk, group_type_index=0, group_key=distinct_id, properties=properties)
                event_properties["$group_0"] = distinct_id
            _create_event(team=self.team, distinct_id=distinct_id, event="example", properties=event_properties)

        for projection, output, expected in (
            ("", "", [("other",)]),
            (", properties.score AS score", ", score", [("other", 3.5)]),
        ):
            result = execute_hogql_query(
                f"WITH names AS (SELECT distinct_id, {scope}.properties.name AS value{projection} FROM events) "
                f"SELECT distinct_id{output} FROM names WHERE value != 'match'",
                team=self.team,
                modifiers=HogQLQueryModifiers(personsOnEventsMode=mode),
                workload=Workload.ONLINE,
            )

            assert result.results == expected

    def test_cte_exposes_converted_joined_person_properties(self) -> None:
        for name, property_type in (("score", "Numeric"), ("started_at", "DateTime")):
            PropertyDefinition.objects.create(
                team=self.team, type=PropertyDefinition.Type.PERSON, name=name, property_type=property_type
            )
        _create_person(
            team=self.team,
            distinct_ids=["example"],
            properties={"score": "3.5", "started_at": "2026-01-01 00:00:00"},
            is_identified=True,
        )
        _create_event(team=self.team, distinct_id="example", event="example")

        result = execute_hogql_query(
            "WITH typed AS (SELECT person.properties.score AS score, person.properties.started_at AS started_at "
            "FROM events) SELECT toFloatOrZero(score), toString(toDateTime(started_at)) FROM typed",
            team=self.team,
            modifiers=HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED),
            workload=Workload.ONLINE,
        )

        assert result.results == [(3.5, "2026-01-01 00:00:00")]

    def test_window_functions_simple(self):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        for person in range(5):
            distinct_id = f"person_{person}_{random_uuid}"
            with time_machine.travel("2020-01-10 00:00:00", tick=False):
                _create_person(
                    properties={"name": f"Person {person}", "random_uuid": random_uuid},
                    team=self.team,
                    distinct_ids=[distinct_id],
                    is_identified=True,
                )
                _create_event(
                    distinct_id=distinct_id,
                    event="random event",
                    team=self.team,
                    properties={"character": "Luigi"},
                )
                flush_persons_and_events()
            with time_machine.travel("2020-01-10 00:10:00", tick=False):
                _create_event(
                    distinct_id=distinct_id,
                    event="random bla",
                    team=self.team,
                    properties={"character": "Luigi"},
                )
                flush_persons_and_events()
            with time_machine.travel("2020-01-10 00:20:00", tick=False):
                _create_event(
                    distinct_id=distinct_id,
                    event="random boo",
                    team=self.team,
                    properties={"character": "Luigi"},
                )
                flush_persons_and_events()

        query = f"""
           select distinct_id,
                  timestamp,
                  event,
                  groupArray(event) OVER (PARTITION BY distinct_id ORDER BY timestamp ASC ROWS BETWEEN 2 PRECEDING AND 1 PRECEDING) AS two_before,
                  groupArray(event) OVER (PARTITION BY distinct_id ORDER BY timestamp ASC ROWS BETWEEN 1 FOLLOWING AND 2 FOLLOWING) AS two_after
             from events
            where timestamp > toDateTime('2020-01-09 00:00:00')
              and distinct_id like '%_{random_uuid}'
         order by distinct_id, timestamp
        """
        response = execute_hogql_query(query, team=self.team)

        expected = []
        for person in range(5):
            expected += [
                (
                    f"person_{person}_{random_uuid}",
                    datetime.datetime(2020, 1, 10, 00, 00, 00, tzinfo=ZoneInfo("UTC")),
                    "random event",
                    [],
                    ["random bla", "random boo"],
                ),
                (
                    f"person_{person}_{random_uuid}",
                    datetime.datetime(2020, 1, 10, 00, 10, 00, tzinfo=ZoneInfo("UTC")),
                    "random bla",
                    ["random event"],
                    ["random boo"],
                ),
                (
                    f"person_{person}_{random_uuid}",
                    datetime.datetime(2020, 1, 10, 00, 20, 00, tzinfo=ZoneInfo("UTC")),
                    "random boo",
                    ["random event", "random bla"],
                    [],
                ),
            ]
        self.assertEqual(response.results, expected)

    def test_window_functions_with_window(self):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        for person in range(5):
            distinct_id = f"person_{person}_{random_uuid}"
            with time_machine.travel("2020-01-10 00:00:00", tick=False):
                _create_person(
                    properties={"name": f"Person {person}", "random_uuid": random_uuid},
                    team=self.team,
                    distinct_ids=[distinct_id],
                    is_identified=True,
                )
                _create_event(
                    distinct_id=distinct_id,
                    event="random event",
                    team=self.team,
                    properties={"character": "Luigi"},
                )
                flush_persons_and_events()
            with time_machine.travel("2020-01-10 00:10:00", tick=False):
                _create_event(
                    distinct_id=distinct_id,
                    event="random bla",
                    team=self.team,
                    properties={"character": "Luigi"},
                )
                flush_persons_and_events()
            with time_machine.travel("2020-01-10 00:20:00", tick=False):
                _create_event(
                    distinct_id=distinct_id,
                    event="random boo",
                    team=self.team,
                    properties={"character": "Luigi"},
                )
                flush_persons_and_events()

        query = f"""
           select distinct_id,
                  timestamp,
                  event,
                  groupArray(event) OVER w1 AS two_before,
                  groupArray(event) OVER w2 AS two_after,
                  row_number() OVER w1 AS rn_1,
                  row_number() OVER w2 AS rn_2,
                  first_value(event) OVER w1 AS first_value_1,
                  last_value(event) OVER w1 AS last_value_1,
                  first_value(event) OVER w2 AS first_value_2,
                  last_value(event) OVER w2 AS last_value_2,
                  rank() OVER w1 AS rank_1,
                  dense_rank() OVER w2 AS rank_2
             from events
            where timestamp > toDateTime('2020-01-09 00:00:00')
              and distinct_id like '%_{random_uuid}'
           window w1 as (PARTITION BY distinct_id ORDER BY timestamp ASC ROWS BETWEEN 2 PRECEDING AND 1 PRECEDING),
                  w2 as (PARTITION BY distinct_id ORDER BY timestamp ASC ROWS BETWEEN 1 FOLLOWING AND 2 FOLLOWING)
         order by distinct_id, timestamp
        """
        response = execute_hogql_query(query, team=self.team)

        expected = []
        for person in range(5):
            expected += [
                (
                    f"person_{person}_{random_uuid}",
                    datetime.datetime(2020, 1, 10, 00, 00, 00, tzinfo=ZoneInfo("UTC")),
                    "random event",
                    [],
                    ["random bla", "random boo"],
                    1,
                    1,
                    "",
                    "",
                    "random bla",
                    "random boo",
                    1,
                    1,
                ),
                (
                    f"person_{person}_{random_uuid}",
                    datetime.datetime(2020, 1, 10, 00, 10, 00, tzinfo=ZoneInfo("UTC")),
                    "random bla",
                    ["random event"],
                    ["random boo"],
                    2,
                    2,
                    "random event",
                    "random event",
                    "random boo",
                    "random boo",
                    2,
                    2,
                ),
                (
                    f"person_{person}_{random_uuid}",
                    datetime.datetime(2020, 1, 10, 00, 20, 00, tzinfo=ZoneInfo("UTC")),
                    "random boo",
                    ["random event", "random bla"],
                    [],
                    3,
                    3,
                    "random event",
                    "random bla",
                    "",
                    "",
                    3,
                    3,
                ),
            ]
        self.assertEqual(response.results, expected)

    def test_between_operators(self):
        cases = [
            ("5 between 1 and 10", 1),
            ("1 between 1 and 10", 1),
            ("10 between 1 and 10", 1),
            ("0 between 1 and 10", 0),
            ("11 between 1 and 10", 0),
            ("5 not between 1 and 10", 0),
            ("0 not between 1 and 10", 1),
            ("11 not between 1 and 10", 1),
            ("10 not between 1 and 10", 0),
            ("null between 1 and 10", 0),
            ("5 between null and 10", 0),
            ("5 between 1 and null", 0),
        ]
        for expr, expected in cases:
            q = f"select {expr}"
            response = execute_hogql_query(q, team=self.team)
            self.assertEqual(response.results, [(expected,)], [q, response.clickhouse])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_with_pivot_table_1_level(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()
            # sample pivot table, testing tuple access
            query = """
                 WITH PIVOT_TABLE_COL_ABC AS (
                             SELECT properties.index as col_a,
                                    event as col_b,
                                    count() as col_c
                               FROM events
                           GROUP BY properties.index,
                                    event
                          ),
                          PIVOT_FUNCTION_1 AS (
                              select col_a, groupArray( (col_b, col_c) ) as g from
                                PIVOT_TABLE_COL_ABC
                                group by col_a
                          ),
                          PIVOT_FUNCTION_2 AS (
                              select col_a, arrayZip( (sumMap( g.1, g.2 ) as x).1, x.2) as r from
                              PIVOT_FUNCTION_1
                              group by col_a
                          )
                   SELECT *
                     FROM PIVOT_FUNCTION_2
                 ORDER BY col_a
            """
            response = execute_hogql_query(
                query,
                team=self.team,
                pretty=False,
            )
            self.assertEqual(
                response.results,
                [("0", [("random event", 1)]), ("1", [("random event", 1)])],
            )
            self.assertResponseMatchesSnapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_with_pivot_table_2_levels(self):
        with time_machine.travel("2020-01-10", tick=False):
            self._create_random_events()
            # sample pivot table, testing tuple access
            query = """
                 WITH PIVOT_TABLE_COL_ABC AS (
                             SELECT properties.index as col_a,
                                    event as col_b,
                                    count() as col_c
                               FROM events
                           GROUP BY properties.index,
                                    event
                          ),
                          PIVOT_FUNCTION_1 AS (
                              select col_a, groupArray( (col_b, col_c) ) as g from
                                PIVOT_TABLE_COL_ABC
                                group by col_a
                          ),
                          PIVOT_FUNCTION_2 AS (
                              select col_a, arrayZip( (sumMap( g.1, g.2 ) as x).1, x.2) as r from
                              PIVOT_FUNCTION_1
                              group by col_a
                          ),
                          final as (select * from PIVOT_FUNCTION_2)
                   SELECT *
                     FROM final
                 ORDER BY col_a
            """
            response = execute_hogql_query(
                query,
                team=self.team,
                pretty=False,
            )
            self.assertEqual(
                response.results,
                [("0", [("random event", 1)]), ("1", [("random event", 1)])],
            )
            self.assertResponseMatchesSnapshot(response)

    def test_property_access_with_arrays(self):
        with time_machine.travel("2020-01-10", tick=False):
            random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
            _create_person(team=self.team, distinct_ids=[f"P{random_uuid}"], is_identified=True)
            _create_event(
                distinct_id=f"P{random_uuid}",
                event="big event",
                team=self.team,
                properties={
                    "string": random_uuid,
                    "array_str": [random_uuid],
                    "obj_array": {"id": [random_uuid]},
                    "array_array_str": [[random_uuid]],
                    "array_obj": [{"id": random_uuid}],
                    "array_obj_array": [{"id": [random_uuid]}],
                    "array_obj_array_obj": [{"id": [{"id": random_uuid}]}],
                },
            )
            flush_persons_and_events()

            alternatives = [
                "properties.string",
                "properties.array_str.1",
                "properties.array_str[1]",
                "properties.obj_array.id.1",
                "properties.obj_array.id[1]",
                "properties.array_array_str.1.1",
                "properties.array_array_str[1][1]",
                "properties.array_obj_array.1.id.1",
                "properties.array_obj_array[1]['id'][1]",
                "properties.array_obj_array_obj.1.id.1.id",
                "properties.array_obj_array_obj[1].id[1].id",
                "properties.array_obj_array_obj[1]['id'][1]['id']",
                "properties.array_obj.1.id",
                "properties.array_obj[1].id",
            ]
            columns = ",".join(alternatives)
            query = f"SELECT {columns} FROM events WHERE properties.string = '{random_uuid}'"
            response = execute_hogql_query(
                query,
                team=self.team,
                pretty=False,
            )
            expected_legacy_clickhouse = (
                f"SELECT "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '') AS string, "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_1)s, %(hogql_val_2)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_3)s, %(hogql_val_4)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_5)s, %(hogql_val_6)s, %(hogql_val_7)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_8)s, %(hogql_val_9)s, %(hogql_val_10)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_11)s, %(hogql_val_12)s, %(hogql_val_13)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_14)s, %(hogql_val_15)s, %(hogql_val_16)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_17)s, %(hogql_val_18)s, %(hogql_val_19)s, %(hogql_val_20)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_21)s, %(hogql_val_22)s, %(hogql_val_23)s, %(hogql_val_24)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_25)s, %(hogql_val_26)s, %(hogql_val_27)s, %(hogql_val_28)s, %(hogql_val_29)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_30)s, %(hogql_val_31)s, %(hogql_val_32)s, %(hogql_val_33)s, %(hogql_val_34)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_35)s, %(hogql_val_36)s, %(hogql_val_37)s, %(hogql_val_38)s, %(hogql_val_39)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_40)s, %(hogql_val_41)s, %(hogql_val_42)s), ''), 'null'), '^\"|\"$', ''), "
                f"replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_43)s, %(hogql_val_44)s, %(hogql_val_45)s), ''), 'null'), '^\"|\"$', '') "
                f"FROM events "
                f"WHERE and(equals(events.team_id, {self.team.pk}), ifNull(equals(replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_46)s), ''), 'null'), '^\"|\"$', ''), %(hogql_val_47)s), 0)) "
                f"LIMIT 100 "
                f"SETTINGS readonly=2, max_execution_time=60, allow_experimental_object_type=1, max_ast_elements=4000000, max_expanded_ast_elements=4000000, max_bytes_before_external_group_by=0, transform_null_in=1, optimize_min_equality_disjunction_chain_length=4294967295, optimize_rewrite_aggregate_function_with_if=0, optimize_min_inequality_conjunction_chain_length=4294967295, allow_experimental_join_condition=1, use_hive_partitioning=0"
            )
            clickhouse = response.clickhouse
            assert clickhouse is not None
            if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
                self.assertIn("FROM events_json AS events", clickhouse)
                self.assertIn(f"{json_dynamic_read_sql('events.properties', ['string'])} AS string", clickhouse)
                self.assertNotIn("JSONExtractRaw(events.properties,", clickhouse)
                for property_key in [
                    "array_str",
                    "obj_array",
                    "array_array_str",
                    "array_obj",
                    "array_obj_array",
                    "array_obj_array_obj",
                ]:
                    self.assertIn(f"events.properties.{property_key}", clickhouse)
                self.assertIn(
                    f"JSONExtractRaw({json_dynamic_read_sql('events.properties', ['array_str'])}, ", clickhouse
                )
                self.assertIn(
                    f"JSONExtractRaw({json_dynamic_read_sql('events.properties', ['obj_array'])}, ", clickhouse
                )
            else:
                self.assertEqual(expected_legacy_clickhouse, clickhouse)
            self.assertEqual(response.results[0], tuple(random_uuid for x in alternatives))

    def test_property_access_with_arrays_zero_index_error(self):
        query = f"SELECT properties.something[0] FROM events"
        with self.assertRaises(QueryError) as e:
            execute_hogql_query(query, team=self.team)
        self.assertEqual(str(e.exception), "SQL indexes start from one, not from zero. E.g: array[1]")

        query = f"SELECT properties.something.0 FROM events"
        with self.assertRaises(QueryError) as e:
            execute_hogql_query(query, team=self.team)
        self.assertEqual(str(e.exception), "SQL indexes start from one, not from zero. E.g: array.1")

    def test_time_window_functions(self):
        query = """
            SELECT
                tumble(toDateTime('2020-01-01'), toIntervalDay('1')),
                tumbleStart(toDateTime('2020-01-01'), toIntervalDay('1')),
                tumbleEnd(toDateTime('2020-01-01'), toIntervalDay('1')),
                hop(toDateTime('2020-01-01'), toIntervalDay('1'), toIntervalDay('2')),
                hopStart(toDateTime('2020-01-01'), toIntervalDay('1'), toIntervalDay('2')),
                hopEnd(toDateTime('2020-01-01'), toIntervalDay('1'), toIntervalDay('2'))
        """

        response = execute_hogql_query(
            query,
            team=self.team,
        )

        self.assertEqual(
            response.results,
            [
                (
                    (
                        datetime.datetime(2020, 1, 1, 0, 0, tzinfo=datetime.UTC),
                        datetime.datetime(2020, 1, 2, 0, 0, tzinfo=datetime.UTC),
                    ),
                    datetime.datetime(2020, 1, 1, 0, 0, tzinfo=datetime.UTC),
                    datetime.datetime(2020, 1, 2, 0, 0, tzinfo=datetime.UTC),
                    (
                        datetime.datetime(2019, 12, 31, 0, 0, tzinfo=datetime.UTC),
                        datetime.datetime(2020, 1, 2, 0, 0, tzinfo=datetime.UTC),
                    ),
                    datetime.datetime(2019, 12, 31, 0, 0, tzinfo=datetime.UTC),
                    datetime.datetime(2020, 1, 2, 0, 0, tzinfo=datetime.UTC),
                )
            ],
        )

    def test_null_equality(self):
        expected = [
            # left op right (result 0=False 1=True)
            ("null", "=", "2", 0),
            ("2", "=", "null", 0),
            ("3", "=", "4", 0),
            ("3", "=", "3", 1),
            ("null", "=", "null", 1),
            ("null", "!=", "2", 1),
            ("2", "!=", "null", 1),
            ("3", "!=", "4", 1),
            ("3", "!=", "3", 0),
            ("null", "!=", "null", 0),
            ("null", "<", "2", 0),
            ("2", "<", "null", 0),
            ("3", "<", "4", 1),
            ("3", "<", "3", 0),
            ("null", "<", "null", 0),
            ("null", "<=", "2", 0),
            ("2", "<=", "null", 0),
            ("3", "<=", "4", 1),
            ("3", "<=", "3", 1),
            ("3", "<=", "2", 0),
            ("null", "<=", "null", 0),
            ("null", ">", "2", 0),
            ("2", ">", "null", 0),
            ("4", ">", "3", 1),
            ("3", ">", "3", 0),
            ("null", ">", "null", 0),
            ("null", ">=", "2", 0),
            ("2", ">=", "null", 0),
            ("4", ">=", "3", 1),
            ("3", ">=", "3", 1),
            ("2", ">=", "3", 0),
            ("null", ">=", "null", 0),
            ("null", "like", "'2'", 0),
            ("'2'", "like", "null", 0),
            ("'3'", "like", "'4'", 0),
            ("'3'", "like", "'3'", 1),
            ("null", "like", "null", 1),
            ("null", "not like", "'2'", 1),
            ("'2'", "not like", "null", 1),
            ("'3'", "not like", "'4'", 1),
            ("'3'", "not like", "'3'", 0),
            ("null", "not like", "null", 0),
            ("null", "ilike", "'2'", 0),
            ("'2'", "ilike", "null", 0),
            ("'3'", "ilike", "'4'", 0),
            ("'3'", "ilike", "'3'", 1),
            ("null", "ilike", "null", 1),
            ("null", "not ilike", "'2'", 1),
            ("'2'", "not ilike", "null", 1),
            ("'3'", "not ilike", "'4'", 1),
            ("'3'", "not ilike", "'3'", 0),
            ("null", "not ilike", "null", 0),
            ("null", "=~", "'2'", 0),
            ("'2'", "=~", "null", 0),
            ("'3'", "=~", "'4'", 0),
            ("'3'", "=~", "'3'", 1),
            ("null", "=~", "null", 1),
            ("null", "!~", "'2'", 1),
            ("'2'", "!~", "null", 1),
            ("'3'", "!~", "'4'", 1),
            ("'3'", "!~", "'3'", 0),
            ("null", "!~", "null", 0),
            ("null", "=~*", "'2'", 0),
            ("'2'", "=~*", "null", 0),
            ("'3'", "=~*", "'4'", 0),
            ("'3'", "=~*", "'3'", 1),
            ("null", "=~*", "null", 1),
            ("null", "!~*", "'2'", 1),
            ("'2'", "!~*", "null", 1),
            ("'3'", "!~*", "'4'", 1),
            ("'3'", "!~*", "'3'", 0),
            ("null", "!~*", "null", 0),
        ]

        for a, op, b, res in expected:
            # works when selecting directly
            query = f"select {a} {op} {b}"
            response = execute_hogql_query(query, team=self.team)
            self.assertEqual(response.results, [(res,)], [query, response.clickhouse])

            # works when selecting via a subquery
            query = f"select a {op} b from (select {a} as a, {b} as b)"
            response = execute_hogql_query(query, team=self.team)
            self.assertEqual(response.results, [(res,)], [query, response.clickhouse])

            # works when selecting via a subquery
            query = f"select {a} {op} b from (select {b} as b)"
            response = execute_hogql_query(query, team=self.team)
            self.assertEqual(response.results, [(res,)], [query, response.clickhouse])

            # works when selecting via a subquery
            query = f"select a {op} {b} from (select {a} as a)"
            response = execute_hogql_query(query, team=self.team)
            self.assertEqual(response.results, [(res,)], [query, response.clickhouse])

    def test_regex_functions(self):
        query = """
            SELECT
                'kala' ~ '.*',
                'kala' =~ '.*',
                'kala' !~ '.*',
                'kala' =~ 'a',
                'kala' !~ 'a',
                'kala' =~ 'A',
                'kala' !~ 'A',
                'kala' ~* 'A',
                'kala' =~* 'A',
                'kala' !~* 'A'
        """

        response = execute_hogql_query(
            query,
            team=self.team,
            pretty=False,
        )

        self.assertEqual(
            response.results,
            [(True, True, False, True, False, False, True, True, True, False)],
        )

    def test_nullish_coalescing(self):
        query = """
            SELECT
                null ?? 1,
                null ?? null ?? 2,
                3 ?? null,
                null ?? 'string',
                1 + (null ?? 2) + 3,
                1 + null ?? 2 + 3,
                10 ?? true ? 20 : 30,
                10 ?? 5 + 10
        """

        response = execute_hogql_query(
            query,
            team=self.team,
        )

        self.assertEqual(
            response.results,
            [(1, 2, 3, "string", 6, 5, 20, 10)],
        )

    def test_numbers_table(self):
        query = "SELECT number from numbers(1, 4)"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(
            response.results,
            [
                (1,),
                (2,),
                (3,),
                (4,),
            ],
        )

        query = "SELECT * from numbers(1, 4)"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(
            response.results,
            [
                (1,),
                (2,),
                (3,),
                (4,),
            ],
        )

        query = "SELECT number from numbers(4)"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(
            response.results,
            [
                (0,),
                (1,),
                (2,),
                (3,),
            ],
        )

        query = "SELECT number from numbers(2 + 2)"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(
            response.results,
            [
                (0,),
                (1,),
                (2,),
                (3,),
            ],
        )

        query = "SELECT number + number + 1 from numbers(2 + 2)"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(
            response.results,
            [
                (1,),
                (3,),
                (5,),
                (7,),
            ],
        )

        query = f"SELECT number from numbers"
        with self.assertRaises(QueryError) as e:
            execute_hogql_query(query, team=self.team)
        self.assertEqual(str(e.exception), "Table function 'numbers' requires arguments")

        query = f"SELECT number from numbers()"
        with self.assertRaises(QueryError) as e:
            execute_hogql_query(query, team=self.team)
        self.assertEqual(str(e.exception), "Table function 'numbers' requires at least 1 argument")

        query = f"SELECT number from numbers(1,2,3)"
        with self.assertRaises(QueryError) as e:
            execute_hogql_query(query, team=self.team)
        self.assertEqual(str(e.exception), "Table function 'numbers' requires at most 2 arguments")

        query = "SELECT number from numbers(2 + ifNull((select 2), 1000))"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(
            response.results,
            [
                (0,),
                (1,),
                (2,),
                (3,),
            ],
        )

        query = "SELECT number from numbers(assumeNotNull(dateDiff('day', toStartOfDay(toDateTime('2011-12-31 00:00:00')), toDateTime('2012-01-14 23:59:59'))))"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(
            response.results,
            [
                (0,),
                (1,),
                (2,),
                (3,),
                (4,),
                (5,),
                (6,),
                (7,),
                (8,),
                (9,),
                (10,),
                (11,),
                (12,),
                (13,),
            ],
        )

    def test_events_table_error_if_function(self):
        query = "SELECT * from events(1, 4)"
        with self.assertRaises(QueryError) as e:
            execute_hogql_query(query, team=self.team)
        self.assertEqual(str(e.exception), "Table 'events' does not accept arguments")

    @parameterized.expand(
        [
            (
                "with_other_variable",
                True,
                "Variable variable_two is missing from query. Did you mean: variable_one?",
            ),
            (
                "without_variables",
                False,
                "Variable variable_two is missing from query",
            ),
        ]
    )
    def test_variables_missing_from_query(self, _name: str, send_other_variable: bool, expected_error: str) -> None:
        insight_variable = InsightVariable.objects.create(
            team=self.team,
            name="Variable One",
            code_name="variable_one",
            type=InsightVariable.Type.STRING,
        )
        variables = (
            {
                "variable_one": HogQLVariable(
                    code_name="variable_one",
                    value="value",
                    variableId=str(insight_variable.id),
                )
            }
            if send_other_variable
            else None
        )

        query = "SELECT {variables.variable_two}"
        with self.assertRaises(QueryError) as e:
            execute_hogql_query(query, team=self.team, variables=variables)
        self.assertEqual(str(e.exception), expected_error)

    @parameterized.expand(
        [
            ("array_value", ["pageview", "signup"], False, ["pageview", "signup"]),
            ("legacy_scalar_value", "pageview", False, ["pageview"]),
            ("missing_value", None, False, []),
            ("explicit_null", ["pageview"], True, []),
        ]
    )
    def test_multiselect_list_variable_is_substituted_as_an_array(
        self, _name: str, value: object | None, is_null: bool, expected: list[str]
    ) -> None:
        insight_variable = InsightVariable.objects.create(
            team=self.team,
            name="Event names",
            code_name="event_names",
            type=InsightVariable.Type.LIST,
            is_multi=True,
        )
        variables = {
            "event_names": HogQLVariable(
                code_name="event_names",
                value=value,
                isNull=is_null,
                variableId=str(insight_variable.id),
            )
        }

        response = execute_hogql_query("SELECT {variables.event_names}", team=self.team, variables=variables)

        self.assertEqual(response.results, [(expected,)])

    @time_machine.travel("2026-08-06 12:00:00", tick=False)
    def test_relative_date_variable_is_resolved_when_the_query_runs(self):
        insight_variable = InsightVariable.objects.create(
            team=self.team,
            name="Start date",
            code_name="start_date",
            type=InsightVariable.Type.DATE,
            default_value="-7d",
        )
        variables = {
            "start_date": HogQLVariable(
                code_name="start_date",
                variableId=str(insight_variable.id),
            )
        }

        response = execute_hogql_query(
            "SELECT toString({variables.start_date})",
            team=self.team,
            variables=variables,
        )

        self.assertEqual(response.results, [("2026-07-30 12:00:00.000000",)])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_hogql_query_filters(self):
        with time_machine.travel("2020-01-10", tick=False):
            random_uuid = self._create_random_events()
            for i in range(10):
                _create_event(
                    distinct_id=random_uuid,
                    event="random event",
                    team=self.team,
                    properties={"index": i, "user_key": random_uuid},
                )
            query = "SELECT event, distinct_id from events WHERE distinct_id={distinct_id} and {filters}"
            filters = HogQLFilters(
                properties=[EventPropertyFilter(key="index", operator="exact", value="4", type="event")]
            )
            placeholders = {"distinct_id": ast.Constant(value=random_uuid)}
            response = execute_hogql_query(
                query,
                team=self.team,
                filters=filters,
                placeholders=placeholders,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertHogQLMatchesSnapshot(response.hogql)
            self.assertEqual(len(response.results), 1)

            filters.dateRange = DateRange(date_from="2020-01-01", date_to="2020-01-02")
            response = execute_hogql_query(
                query,
                team=self.team,
                filters=filters,
                placeholders=placeholders,
                pretty=False,
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertHogQLMatchesSnapshot(response.hogql)
            self.assertEqual(len(response.results), 0)

            filters.dateRange = DateRange(date_from="2020-01-01", date_to="2020-02-02")
            response = execute_hogql_query(query, team=self.team, filters=filters, placeholders=placeholders)
            self.assertEqual(len(response.results), 1)

    def test_clickhouse_timestamp_handling(self):
        query = """
            SELECT
                issue_id AS id,
                count(DISTINCT uuid) AS occurrences,
                count(DISTINCT nullIf($session_id, '')) AS sessions,
                count(DISTINCT distinct_id) AS users,
                max(timestamp) AS last_seen,
                min(timestamp) AS first_seen,
                reverse(arrayMap(x -> countEqual(groupArray(dateDiff('hour', toStartOfHour(timestamp), toStartOfHour(now()))), x), range(24))) AS volumeDay,
                reverse(arrayMap(x -> countEqual(groupArray(dateDiff('day', toStartOfDay(timestamp), toStartOfDay(now()))), x), range(31))) AS volumeMonth,
                reverse(arrayMap(x -> countEqual(groupArray(dateDiff('hour', toStartOfHour(timestamp), toStartOfHour(now()))), x), range(168))) AS customVolume
            FROM
                events
            WHERE
                and(
                    equals(event, '$exception'),
                    isNotNull(issue_id),
                    or(
                        and(greater(timestamp, toDateTime('2025-02-10 23:53:03.175952+02:30')), less(timestamp, toDateTime('2025-02-11 23:53'))),
                        and(greater(timestamp, toDateTime('2025-02-12 23:53:03')), less(timestamp, toDateTime('2025-02-13 23:53:03.175952')))
                    )
                )
            GROUP BY
                issue_id
            ORDER BY
                occurrences DESC
            LIMIT 51
            OFFSET 0
        """

        with time_machine.travel("2025-02-15 22:52:00", tick=False):
            response = execute_hogql_query(query, team=self.team, pretty=False)
            self.assertEqual(response.results, [])
            self.assertResponseMatchesSnapshot(response)

    def test_timestamp_subtraction_is_a_numeric_duration(self):
        # Reading the duration and converting it each failed the whole query with code 43.
        response = execute_hogql_query(
            "SELECT gap, toDate(gap) FROM (SELECT toDateTime(200000) - toDateTime(100000) AS gap)",
            team=self.team,
            pretty=False,
        )
        self.assertEqual(response.results, [(100000, datetime.date(1970, 1, 2))])

        # An events timestamp is DateTime64, so its duration is a Decimal, rejected with code 44.
        response = execute_hogql_query(
            "SELECT toDate(gap) FROM (SELECT toDateTime64(200000, 6) - toDateTime64(100000, 6) AS gap)",
            team=self.team,
            pretty=False,
        )
        self.assertEqual(response.results, [(datetime.date(1970, 1, 2),)])

    def test_hogql_query_filters_empty_true(self):
        query = "SELECT event from events where {filters}"
        response = execute_hogql_query(
            query,
            team=self.team,
            pretty=False,
        )
        self.assertEqual(response.hogql, "SELECT event FROM events WHERE true LIMIT 100")

    def test_hogql_query_filters_double_error(self):
        query = "SELECT event from events where {filters}"
        with self.assertRaises(ValueError) as e:
            execute_hogql_query(
                query,
                team=self.team,
                filters=HogQLFilters(),
                placeholders={"filters": ast.Constant(value=True)},
            )
        self.assertEqual(
            str(e.exception),
            "Query contains 'filters' both as placeholder and as a query parameter.",
        )

    def test_hogql_query_filters_alias(self):
        with time_machine.travel("2020-01-10", tick=False):
            random_uuid = self._create_random_events()
            query = "SELECT event, distinct_id from events e WHERE {filters}"
            filters = HogQLFilters(
                properties=[
                    EventPropertyFilter(
                        key="random_uuid",
                        operator="exact",
                        value=random_uuid,
                        type="event",
                    )
                ]
            )
            response = execute_hogql_query(
                query,
                team=self.team,
                filters=filters,
                pretty=False,
            )
            self.assertEqual(
                response.hogql,
                f"SELECT event, distinct_id FROM events AS e WHERE equals(properties.random_uuid, '{random_uuid}') LIMIT 100",
            )
            self.assertResponseMatchesSnapshot(response)
            self.assertEqual(len(response.results), 2)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_hogql_union_all_limits(self):
        query = "SELECT event FROM events UNION ALL SELECT event FROM events"
        response = execute_hogql_query(
            query,
            team=self.team,
            pretty=False,
        )
        self.assertEqual(
            response.hogql,
            f"SELECT event FROM events LIMIT 100 UNION ALL SELECT event FROM events LIMIT 100",
        )
        self.assertResponseMatchesSnapshot(response)

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_hogql_query_session_filters(self):
        with time_machine.travel("2024-07-05", tick=False):
            s1 = str(uuid7("2024-07-03", 42))
            s2 = str(uuid7("2024-07-04", 43))
            _create_event(
                distinct_id=s1,
                event="$pageview",
                team=self.team,
                properties={"$session_id": s1, "$current_url": "https://example.com/1"},
            )
            _create_event(
                distinct_id=s2,
                event="$pageview",
                team=self.team,
                properties={"$session_id": s2, "$current_url": "https://example.com/2"},
            )
            query = "SELECT session_id, $entry_current_url from sessions WHERE {filters}"
            filters = HogQLFilters(
                properties=[
                    SessionPropertyFilter(key="$entry_current_url", operator="exact", value="https://example.com/1")
                ]
            )
            response = execute_hogql_query(
                query,
                team=self.team,
                filters=filters,
                placeholders={},
                pretty=False,
            )
            assert response.hogql is not None
            self.assertResponseMatchesSnapshot(response)
            self.assertHogQLMatchesSnapshot(response.hogql)
            self.assertEqual(response.results, [(s1, "https://example.com/1")])

    @pytest.mark.usefixtures("unittest_snapshot")
    def test_hogql_query_filters_session_date_range(self):
        with time_machine.travel("2024-07-05", tick=False):
            s1 = str(uuid7("2024-07-03", 42))
            s2 = str(uuid7("2024-07-05", 43))
            _create_event(
                distinct_id=s1,
                event="$pageview",
                team=self.team,
                properties={"$session_id": s1, "$current_url": "https://example.com/1"},
                timestamp="2024-07-03T00:00:00Z",
            )
            _create_event(
                distinct_id=s2,
                event="$pageview",
                team=self.team,
                properties={"$session_id": s2, "$current_url": "https://example.com/2"},
                timestamp="2024-07-05T00:00:00Z",
            )
            query = "SELECT session_id, $entry_current_url from sessions WHERE {filters}"
            filters = HogQLFilters(dateRange=DateRange(date_from="2024-07-04", date_to="2024-07-06"))
            response = execute_hogql_query(
                query,
                team=self.team,
                filters=filters,
                placeholders={},
                pretty=False,
            )
            assert response.hogql is not None
            self.assertResponseMatchesSnapshot(response)
            self.assertHogQLMatchesSnapshot(response.hogql)
            self.assertEqual(response.results, [(s2, "https://example.com/2")])

    def test_events_sessions_table(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            random_uuid = self._create_random_events()
            session_id = str(uuid7())

        with time_machine.travel("2020-01-10 12:10:00", tick=False):
            _create_event(
                distinct_id=random_uuid,
                event="random event",
                team=self.team,
                properties={"$session_id": session_id},
            )
        with time_machine.travel("2020-01-10 12:20:00", tick=False):
            _create_event(
                distinct_id=random_uuid,
                event="random event",
                team=self.team,
                properties={"$session_id": session_id},
            )

        query = "SELECT session.session_id, session.$session_duration from events WHERE distinct_id={distinct_id} order by timestamp"
        response = execute_hogql_query(
            query, team=self.team, placeholders={"distinct_id": ast.Constant(value=random_uuid)}
        )
        assert response.results == [
            (session_id, 600),
            (session_id, 600),
        ]

    def test_db_created_once(self):
        # This test will start failing when we cache the DB creation - that's fine, just delete or change it.
        # In the ideal future, most queries will not need to create the DB.
        # In the present (your past), this test was added because we were creating it twice per query.
        query = "SELECT 1"
        with patch("posthog.hogql.database.database.Database.create_for") as create_for_mock:
            execute_hogql_query(query, team=self.team)
            create_for_mock.assert_called_once()

    def test_sortable_semver(self):
        # Only strict X.Y.Z versions sort by their numeric value. Invalid inputs
        # (leading zeros, wrong arity, trailing garbage) become NULL and sort
        # together — see test_sortable_semver_rejects_invalid for explicit checks.
        query = "SELECT arrayJoin(['0.2354.2', '1.0.0', '1.1.0', '1.2.0', '1.10.0', '1.1000.0', '2.0.0', '2.2.1']) AS semver ORDER BY sortableSemVer(semver) DESC"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(
            response.results,
            [
                ("2.2.1",),
                ("2.0.0",),
                ("1.1000.0",),
                ("1.10.0",),
                ("1.2.0",),
                ("1.1.0",),
                ("1.0.0",),
                ("0.2354.2",),
            ],
        )

    @parameterized.expand(
        [
            ("plain", "1.2.3", [1, 2, 3]),
            ("v_prefix", "v1.2.3", [1, 2, 3]),
            ("prerelease_suffix", "1.2.3-alpha.1", [1, 2, 3]),
            ("build_metadata_suffix", "1.2.3+build.42", [1, 2, 3]),
            ("all_zero", "0.0.0", [0, 0, 0]),
            ("large_minor", "1.1000.0", [1, 1000, 0]),
            ("whitespace_padded", "  1.2.3  ", [1, 2, 3]),
        ]
    )
    def test_sortable_semver_output_valid(self, _name: str, version: str, expected: list[int]) -> None:
        response = execute_hogql_query(f"SELECT sortableSemVer({version!r})", team=self.team)
        self.assertEqual(response.results, [(expected,)])

    @parameterized.expand(
        [
            ("leading_zero_in_minor", "3.07"),  # the user-reported bug
            ("leading_zero_in_major", "01.2.3"),
            ("leading_zero_in_patch", "1.2.03"),
            ("leading_zeros_all_components", "01.02.03"),
            ("two_part_simple", "3.7"),
            ("two_part_with_zero", "3.0"),
            ("two_part_large", "0.9"),
            ("four_parts", "1.2.3.4"),
            ("four_parts_large", "1.9.233434.10"),
            ("five_parts", "0.0.0.0.1000"),
            ("trailing_garbage", "2.2.0.betabac"),
            ("empty_component", "1..2.3"),
            ("leading_dot", ".1.2.3"),
            ("trailing_dot", "1.2.3."),
            ("negative_component", "1.-2.3"),
            ("non_numeric", "not-a-version"),
            ("empty_string", ""),
        ]
    )
    def test_sortable_semver_rejects_invalid(self, _name: str, version: str) -> None:
        # All inputs match the Rust `semver` crate's rejection behavior — blast
        # radius now mirrors what flag evaluation does at runtime. Invalid input
        # becomes [NULL] (Array(Nullable(Int64))), so any element-wise comparison
        # in WHERE evaluates to NULL — falsy — and the row is excluded from semver
        # filters. We can't use `IS NULL` on the array itself (ClickHouse forbids
        # Nullable(Array(...))), so probe for a NULL element instead.
        response = execute_hogql_query(
            f"SELECT arrayExists(x -> x IS NULL, sortableSemVer({version!r})) AS is_invalid",
            team=self.team,
        )
        self.assertEqual(response.results, [(True,)], f"expected {version!r} to parse as [NULL]")

    @parameterized.expand(
        [
            # Valid versions compare exactly as you'd expect.
            ("gte_true", ">=", "3.7.1", "3.7.0", True),
            ("gte_false", ">=", "3.6.9", "3.7.0", False),
            ("lt_true", "<", "3.6.9", "3.7.0", True),
            ("eq_true", "=", "3.7.0", "3.7.0", True),
            ("eq_false", "=", "3.6.9", "3.7.0", False),
        ]
    )
    def test_sortable_semver_valid_comparison(self, _name: str, op: str, lhs: str, rhs: str, expected: bool) -> None:
        # Raw sortableSemVer-to-sortableSemVer comparisons of valid versions behave
        # like ordinary array comparisons. Behaviour with an *invalid* version is
        # delegated to the caller — see property.py's `_gate_on_valid_semver` for
        # the WHERE-clause path used by blast radius and feature-flag filters, which
        # excludes invalid versions before this comparison ever runs.
        response = execute_hogql_query(
            f"SELECT sortableSemVer({lhs!r}) {op} sortableSemVer({rhs!r})",
            team=self.team,
        )
        self.assertEqual(response.results, [(expected,)])

    def test_exchange_rate_table(self):
        query = "SELECT DISTINCT currency FROM exchange_rate LIMIT 500"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(len(response.results), len(SUPPORTED_CURRENCY_CODES))

    def test_currency_conversion(self):
        query = "SELECT convertCurrency('USD', 'EUR', 100, _toDate('2024-01-01'))"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(response.results, [(Decimal("90.49"),)])

    def test_currency_conversion_with_string_date(self):
        query = "SELECT convertCurrency('USD', 'EUR', 100, '2024-01-01')"
        with self.assertRaises(InternalCHQueryError) as e:
            execute_hogql_query(query, team=self.team)
        assert e.exception.code in (43, 44)

    def test_currency_conversion_with_bogus_currency_from(self):
        query = "SELECT convertCurrency('BOGUS', 'EUR', 100, _toDate('2024-01-01'))"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(response.results, [(Decimal("0"),)])

    def test_currency_conversion_with_null_currency_from(self):
        # A source row with no currency must convert to 0 like an unknown one, not fail the whole query.
        query = (
            "SELECT convertCurrency(c, 'EUR', 100, _toDate('2024-01-01')) FROM (SELECT arrayJoin([NULL, 'USD']) AS c)"
        )
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(response.results, [(Decimal("0"),), (Decimal("90.49"),)])

    def test_currency_conversion_with_bogus_currency_to(self):
        query = "SELECT convertCurrency('USD', 'BOGUS', 100, _toDate('2024-01-01'))"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(response.results, [(Decimal("0"),)])

    # Returns today's date if no date is provided
    # which will simply use the latest rate from `historical.csv`
    # from 2024-12-31
    def test_currency_conversion_without_date(self):
        query = "SELECT convertCurrency('USD', 'EUR', 100)"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(response.results, [(Decimal("96.21"),)])

    def test_currency_conversion_nested(self):
        query = "SELECT convertCurrency('EUR', 'USD', convertCurrency('USD', 'EUR', 100, _toDate('2020-03-15')), _toDate('2020-03-15'))"
        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(response.results, [(Decimal("100.00"),)])

    def test_currency_conversion_super_nested(self):
        amount = "2123.4308"
        query = """
            SELECT convertCurrency(
                'JPY', 'USD',
                convertCurrency(
                    'GBP', 'JPY',
                    convertCurrency(
                        'EUR', 'GBP',
                        convertCurrency(
                            'USD', 'EUR', {amount}, {date}
                        ), {date}
                    ), {date}
                ), {date}
            )
        """.format(amount=amount, date="_toDate('2020-03-15')")

        response = execute_hogql_query(query, team=self.team)
        self.assertEqual(response.results, [(Decimal(amount),)])

    def test_metadata_handles_lazy_joins(self):
        query = "SELECT events.session.id from events"
        response = execute_hogql_query(query, team=self.team, modifiers=HogQLQueryModifiers(debug=True))
        assert response and response.metadata and response.metadata.ch_table_names
        assert any("sessions" in name for name in response.metadata.ch_table_names)

    @patch("posthog.hogql.query.sync_execute")
    def test_debug_mode_preserves_prepare_error_without_executing_clickhouse(self, mock_sync_execute):
        def prepare_ast_for_printing_side_effect(*args, **kwargs):
            if kwargs.get("dialect") == "clickhouse":
                raise ExposedHogQLError("debug failure")
            return unmocked_prepare_ast_for_printing(*args, **kwargs)

        with patch("posthog.hogql.query.prepare_ast_for_printing", side_effect=prepare_ast_for_printing_side_effect):
            response = execute_hogql_query("SELECT 1", team=self.team, modifiers=HogQLQueryModifiers(debug=True))

        self.assertEqual(response.error, "debug failure")
        self.assertEqual(response.clickhouse, "")
        mock_sync_execute.assert_not_called()

    def test_transient_s3_error_is_retried_once(self):
        transient_error = CHQueryErrorS3Error("S3 error occurred.", code=499)
        with (
            patch(
                "posthog.hogql.query.sync_execute", side_effect=[transient_error, ([(1,)], [("1", "UInt8")])]
            ) as mock_sync_execute,
            patch("posthog.hogql.query.sleep") as mock_sleep,
        ):
            response = execute_hogql_query("SELECT 1", team=self.team)

        self.assertEqual(response.results, [(1,)])
        self.assertEqual(mock_sync_execute.call_count, 2)
        mock_sleep.assert_called_once()

    def test_transient_s3_error_raises_after_retry_fails(self):
        transient_error = CHQueryErrorS3Error("S3 error occurred.", code=499)
        with (
            patch("posthog.hogql.query.sync_execute", side_effect=transient_error) as mock_sync_execute,
            patch("posthog.hogql.query.sleep"),
        ):
            with self.assertRaises(CHQueryErrorS3Error):
                execute_hogql_query("SELECT 1", team=self.team)

        self.assertEqual(mock_sync_execute.call_count, 2)

    def test_invalid_utf8_string_results_raise_an_actionable_error(self):
        with self.assertRaises(QueryError) as error:
            execute_hogql_query(
                "SELECT unhex('41FF') AS invalid_scalar, [unhex('42FF')] AS invalid_array, "
                "map('key', unhex('43FF')) AS invalid_map",
                team=self.team,
                query_type="HogQLQuery",
            )

        self.assertEqual(
            str(error.exception),
            "Query result column(s) 'invalid_scalar', 'invalid_array', 'invalid_map' contain raw bytes that cannot "
            "be returned as JSON. Encode the affected values with `hex()` or `base64Encode()` in your query to "
            "preserve the original bytes.",
        )

        response = execute_hogql_query(
            "SELECT hex(unhex('41FF')) AS hex_value, base64Encode(unhex('41FF')) AS base64_value", team=self.team
        )

        self.assertEqual(response.results, [("41FF", "Qf8=")])

    @parameterized.expand(
        [
            ("small_query", ""),
            ("query_over_default_ast_limit", f", length([{', '.join(['rand()'] * 30_000)}]) AS many_values"),
        ]
    )
    def test_unreadable_result_type_names_the_columns_that_return_it(self, _name: str, extra_columns: str) -> None:
        with self.assertRaises(CHQueryErrorUnknownType) as error:
            execute_hogql_query(
                "SELECT 1 AS readable, if(rand() > 0, 1, 'a') AS mixed, "
                f"if(rand() > 0, 2, 'b') AS also_mixed, toString(1) AS also_readable{extra_columns}",
                team=self.team,
            )

        self.assertTrue(
            str(error.exception).startswith(
                "The `mixed` and `also_mixed` columns have type `Variant`, which PostHog can't send back in results."
            ),
            str(error.exception),
        )

    @parameterized.expand(
        [
            ("describe_times_out", ClickHouseQueryTimeOut()),
            ("describe_fails", InternalCHQueryError("Unknown error.", code=1000)),
        ]
    )
    def test_unreadable_result_type_keeps_the_original_error_when_describe_fails(
        self, _name: str, describe_error: Exception
    ) -> None:
        original_error = unknown_type_error("Variant(String, UInt8)")
        with patch("posthog.hogql.query.sync_execute", side_effect=[original_error, describe_error]):
            with self.assertRaises(CHQueryErrorUnknownType) as error:
                execute_hogql_query("SELECT 1 AS mixed", team=self.team)

        self.assertIs(error.exception, original_error)
        self.assertIsNot(error.exception.__cause__, error.exception)

    @parameterized.expand(
        [
            (
                "sql_query",
                "HogQLQuery",
                "Query result column(s) 'invalid_map_keys' contain raw bytes that cannot be returned as JSON. "
                "Encode the affected values with `hex()` or `base64Encode()` in your query to preserve the original "
                "bytes.",
                False,
            ),
            (
                "built_query",
                "hogql_query",
                "Some values in these results aren't valid text, so the results can't be shown. "
                "Check the event and person properties used here for values with invalid characters.",
                True,
            ),
        ]
    )
    @patch("posthog.hogql.query.capture_exception")
    def test_invalid_utf8_map_keys_raise_an_actionable_error(
        self, _name: str, query_type: str, expected_error: str, captured: bool, mock_capture_exception: mock.MagicMock
    ) -> None:
        with self.assertRaises(QueryError) as error:
            execute_hogql_query(
                "SELECT map(unhex('FF'), 1, unhex('FE'), 2) AS invalid_map_keys",
                team=self.team,
                query_type=query_type,
            )

        self.assertEqual(str(error.exception), expected_error)
        self.assertEqual(mock_capture_exception.called, captured)

    def test_non_transient_errors_are_not_retried(self):
        with (
            patch(
                "posthog.hogql.query.sync_execute", side_effect=InternalCHQueryError("Unknown error.", code=1000)
            ) as mock_sync_execute,
            patch("posthog.hogql.query.sleep") as mock_sleep,
        ):
            with self.assertRaises(InternalCHQueryError):
                execute_hogql_query("SELECT 1", team=self.team)

        self.assertEqual(mock_sync_execute.call_count, 1)
        mock_sleep.assert_not_called()


class TestQueryStatsRecording(BaseTest):
    def test_the_executor_records_each_execution_including_a_killed_run(self) -> None:
        # The trigger reads the run's executions off the scope, so the executor must record one for
        # every ClickHouse call, and a run ClickHouse kills has to be recorded with what it read.
        def ok(sql, values, **kwargs):
            record(rows_read=42, duration_ms=1.0)
            return ([[0]], [("count()", "UInt64")])

        with query_stats_scope(retain_ast=True) as stats:
            with mock.patch("posthog.hogql.query.sync_execute", side_effect=ok):
                execute_hogql_query("select count() from events", team=self.team, query_type="test")
        assert len(stats.executions) == 1
        assert stats.executions[0].rows_read == 42
        assert stats.executions[0].tree is not None
        recorded_settings = stats.executions[0].settings
        assert recorded_settings is not None and recorded_settings.max_ast_elements == 4_000_000

        def killed(sql, values, **kwargs):
            record(rows_read=90, duration_ms=1.0)
            raise ClickHouseQueryMemoryLimitExceeded()

        with query_stats_scope(retain_ast=True) as killed_stats:
            with self.assertRaises(ClickHouseQueryMemoryLimitExceeded):
                with mock.patch("posthog.hogql.query.sync_execute", side_effect=killed):
                    execute_hogql_query("select count() from events", team=self.team, query_type="test")
        assert len(killed_stats.executions) == 1
        assert killed_stats.executions[0].rows_read == 90


class TestColumnsWithType(SimpleTestCase):
    def test_matches_whole_type_names_only(self) -> None:
        names = ["clock", "timestamp", "precise_timestamp", "clocks"]
        column_types = ["Time", "DateTime", "DateTime64(3)", "Array(Time)"]

        self.assertEqual(columns_with_type(names, column_types, "Time"), ["clock", "clocks"])
