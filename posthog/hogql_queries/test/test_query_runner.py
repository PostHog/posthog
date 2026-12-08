import json
import time
import threading
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Optional, cast
from zoneinfo import ZoneInfo

import pytest
import time_machine
from posthog.test.base import APIBaseTest, BaseTest, ClickhouseTestMixin, cleanup_materialized_columns
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.db import OperationalError, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from clickhouse_driver.errors import ServerException
from parameterized import parameterized
from pydantic import BaseModel
from rest_framework.exceptions import NotFound, ValidationError

from posthog.schema import (
    ActorsQuery,
    ActorsQueryResponse,
    BounceRatePageViewMode,
    CachedHogQLQueryResponse,
    CacheMissResponse,
    CurrencyCode,
    DashboardFilter,
    DataTableNode,
    DataVisualizationNode,
    DateRange,
    EventsNode,
    EventsQuery,
    GroupsQuery,
    HogQLFilters,
    HogQLQuery,
    HogQLQueryModifiers,
    InCohortVia,
    InlineCohortCalculation,
    InsightVizNode,
    IntervalType,
    MaterializationMode,
    PersonsArgMaxVersion,
    PersonsOnEventsMode,
    PropertyType,
    PropertyValuesQuery,
    QueryLogTags,
    SessionsQuery,
    SessionsTimelineQuery,
    SessionsV2JoinMode,
    SessionTableVersion,
    TestBasicQueryResponse as TheTestBasicQueryResponse,
    TestCachedBasicQueryResponse as TheTestCachedBasicQueryResponse,
    TrendsQuery,
)

from posthog.hogql import ast
from posthog.hogql.constants import LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database, credential_denied_scopes, read_posthog_table_scopes
from posthog.hogql.database.request_scope import SharedDatabases, sharing_databases
from posthog.hogql.errors import QueryError, ResolutionError, TableAccessDeniedError
from posthog.hogql.parser import parse_select
from posthog.hogql.query_stats import get_active, notify_query_started, record

from posthog.api.services.query import _run_query_runner
from posthog.auth import ProjectSecretAPIKeyUser
from posthog.clickhouse.client.connection import ClickHouseUser, Workload
from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.clickhouse.query_tagging import reset_query_tags, tag_queries, tags_context
from posthog.constants import AvailableFeature
from posthog.errors import ExposedCHQueryError, wrap_clickhouse_query_error
from posthog.event_usage import EventSource
from posthog.exceptions import (
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQuerySizeExceeded,
    ClickHouseQueryTimeOut,
    QueryRanConcurrently,
)
from posthog.hogql_queries.actors_query_runner import ActorsQueryRunner
from posthog.hogql_queries.hogql_query_runner import HogQLQueryRunner
from posthog.hogql_queries.query_failure_handling import budget_for_limit_context, classify_failure
from posthog.hogql_queries.query_runner import (
    CACHE_ENTRY_READ_SCOPES_KEY,
    SHARED_FORCE_BLOCKING_STALENESS_WINDOW,
    AnalyticsQueryRunner,
    CacheKeyIgnoredField,
    ExecutionMode,
    QueryRunner,
    QueryRunnerWithHogQLContext,
    get_query_runner,
    get_query_runner_or_none,
    shared_insights_execution_mode,
)
from posthog.hogql_queries.utils.event_usage import PROPERTY_USAGE_TRACKING_FLAG
from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.models.event.new_events_schema import get_events_route
from posthog.models.instance_setting import override_instance_config
from posthog.models.organization import OrganizationMembership
from posthog.models.project_secret_api_key import ProjectSecretAPIKey
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.team.team import Team, WeekStartDay
from posthog.models.team.team_revenue_analytics_config import TeamRevenueAnalyticsConfig
from posthog.models.user import User
from posthog.query_cache import (
    QueryCache,
    storage as qc_storage,
)
from posthog.query_cache.failures import (
    BASE_BACKOFF,
    BUDGET_EXTENDED,
    BUDGET_INTERACTIVE,
    KIND_POLICIES,
    QueryFailureCache,
    WarmingQueryFailureCache,
)
from posthog.query_cache.read_history import days_read_at_this_time
from posthog.query_cache.single_flight import (
    QUERY_SINGLE_FLIGHT_FLAG,
    FlightWait,
    QuerySingleFlight,
    SharedFailure,
    skip_query_single_flight,
)
from posthog.query_cache.storage import entry_redis_key
from posthog.query_scan.flag import QueryScanFlag, QueryScanMode
from posthog.shared_link_user import SharedLinkUser
from posthog.slo.types import SloOutcome
from posthog.utils import generate_cache_key, to_json

from products.access_control.backend.facade.user_access_control import UserAccessControl, UserAccessControlError
from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.property_access_control import PropertyAccessLevel
from products.customer_analytics.backend.facade.constants import DEFAULT_ACTIVITY_EVENT
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_tools.backend.facade.models import DataWarehouseJoin
from products.event_definitions.backend.models.property_definition import PropertyDefinition
from products.product_analytics.backend.facade.queries import TrendsQueryRunner
from products.revenue_analytics.backend.views.test.data.structure import REVENUE_ANALYTICS_CONFIG_SAMPLE_EVENT
from products.warehouse_sources.backend.facade.models import DataWarehouseTable

MARKETING_ANALYTICS_SOURCES_MAP_SAMPLE = {
    "01977f7b-7f29-0000-a028-7275d1a767a4": {
        "cost": "cost",
        "date": "date",
        "clicks": "clicks",
        "source": "_metadata_launched_at",
        "campaign": "campaignname",
        "currency": "const:USD",
        "impressions": "impressions",
    },
}


class TheTestQuery(BaseModel):
    kind: Literal["TestQuery"] = "TestQuery"
    some_attr: str
    other_attr: Optional[list[Any]] = []
    tags: QueryLogTags | None = None


def setup_test_query_runner_class(base: type[QueryRunner] = QueryRunner):
    """Setup required methods and attributes of the abstract base class."""

    class TestQueryRunner(base):  # type: ignore[misc, valid-type]
        query: TheTestQuery
        cached_response: TheTestCachedBasicQueryResponse

        def _calculate(self):
            return TheTestBasicQueryResponse(
                results=[
                    ["row", 1, 2, 3],
                    (i for i in range(10)),  # Test support of cache.set with iterators
                ]
            )

        def _refresh_frequency(self) -> timedelta:
            return timedelta(minutes=4)

        def _is_stale(self, last_refresh: Optional[datetime], lazy: bool = False, *args, **kwargs) -> bool:
            if not last_refresh:
                raise ValueError("Cached results require a last_refresh")

            if lazy:
                return last_refresh + timedelta(days=1) <= datetime.now(tz=ZoneInfo("UTC"))
            return last_refresh + timedelta(minutes=10) <= datetime.now(tz=ZoneInfo("UTC"))

    TestQueryRunner.__abstractmethods__ = frozenset()

    return TestQueryRunner


_QUERY_SCAN_FLAG_SHOW = QueryScanFlag(mode=QueryScanMode.SHOW, floor_ms=1000, event_ratio=0.1, persons_ratio=0.5)
_KINDS_WITH_THE_TEST_KIND = frozenset({"TestQuery"})
_QUERY_SCAN_FLAG_LOG_ONLY = QueryScanFlag(
    mode=QueryScanMode.LOG_ONLY, floor_ms=1000, event_ratio=0.1, persons_ratio=0.5
)


def _calculate_recording_clickhouse_stats(_self):
    record(rows_read=12, duration_ms=34.0, workload="ONLINE")
    stats = get_active()
    assert stats is not None
    stats.add_reads(warehouse_table_ids={"table-b", "table-a"}, saved_query_ids={"view-a"})
    stats.add_direct_source("source-a")
    return TheTestBasicQueryResponse(results=[])


def _calculate_without_clickhouse(_self):
    return TheTestBasicQueryResponse(results=[])


def _add_user_modifier(_user: User, _team: Team, modifiers: HogQLQueryModifiers | None) -> HogQLQueryModifiers:
    changed = (modifiers or HogQLQueryModifiers()).model_copy()
    changed.typeAwareCastSimplification = True
    return changed


def _shared_link_user(team: Team) -> User:
    # The share link is its authorization, so the query runs, but there is no user row the worker
    # could resolve back.
    configuration = SharingConfiguration.objects.create(team=team, enabled=True)
    return cast("User", SharedLinkUser(configuration))


def _chain(exc: Exception, cause: Exception) -> Exception:
    exc.__cause__ = cause
    return exc


class TestQueryRunner(BaseTest):
    maxDiff = None

    def tearDown(self):
        super().tearDown()
        cache.clear()

    def setup_test_query_runner_class(self, base: type[QueryRunner] = QueryRunner):
        return setup_test_query_runner_class(base)

    @parameterized.expand([(False,), (True,)])
    def test_run_pins_its_events_route_for_lookups(self, events_json: bool) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()
        routes: list[HogQLQueryModifiers | None] = []

        def calculate(_runner: QueryRunner) -> TheTestBasicQueryResponse:
            routes.append(get_events_route())
            return TheTestBasicQueryResponse(results=[])

        runner = TestQueryRunner(
            query={"some_attr": "bla"}, team=self.team, modifiers=HogQLQueryModifiers(useNewEventsSchema=events_json)
        )
        with mock.patch.object(TestQueryRunner, "_calculate", autospec=True, side_effect=calculate):
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        assert routes == [HogQLQueryModifiers(useNewEventsSchema=events_json)]
        assert get_events_route() is None

    def test_sync_warning_attach_preserves_other_warning_kinds(self):
        # The accumulator attach replaces the response's warnings with the collected sync warnings.
        # Access control warnings ride the same shared field and were silently dropped whenever a
        # sync warning was present.
        from posthog.schema import AccessControlFilterWarning, DataWarehouseSyncWarning

        from posthog.hogql.warehouse_warnings import record_warnings

        TestQueryRunner = self.setup_test_query_runner_class()
        sync_warning = DataWarehouseSyncWarning(
            table_name="paid_bills",
            schema_name="paid_bills",
            source_type="Stripe",
            status="Failed",
            message="sync failed",
        )
        ac_warning = AccessControlFilterWarning(
            resources=["insight"], message="Results may exclude insights you don't have access to"
        )

        def calculate_with_warnings(_self):
            record_warnings([sync_warning])
            response = TheTestBasicQueryResponse(results=[])
            response.warnings = [ac_warning]
            return response

        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)
        with mock.patch.object(TestQueryRunner, "_calculate", autospec=True, side_effect=calculate_with_warnings):
            response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        warnings = [w if isinstance(w, dict) else w.model_dump() for w in response.warnings or []]
        assert any(w.get("table_name") == "paid_bills" for w in warnings)
        assert any(w.get("resources") == ["insight"] for w in warnings)

    @parameterized.expand(
        [
            ("flag on for a real user", _QUERY_SCAN_FLAG_SHOW, True, True, True),
            ("flag off", None, True, True, False),
            # The worker resolves no user for a shared-link viewer, and the summary describes the
            # project's data volume to someone outside it.
            ("flag on for a shared link viewer", _QUERY_SCAN_FLAG_SHOW, False, True, False),
            # A warehouse query over a direct connection never reaches ClickHouse, and a summary of
            # zeros would tell the person it read nothing in no time.
            ("a run that never reached clickhouse", _QUERY_SCAN_FLAG_SHOW, True, False, False),
        ]
    )
    def test_query_scan_summary_attached_only_for_a_flagged_team_and_a_real_user(
        self, _name, flag, real_user, reached_clickhouse, expect_summary
    ):
        TestQueryRunner = self.setup_test_query_runner_class()
        user = self.user if real_user else _shared_link_user(self.team)
        calculate = _calculate_recording_clickhouse_stats if reached_clickhouse else _calculate_without_clickhouse

        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)
        with (
            mock.patch("posthog.hogql_queries.query_runner.get_query_scan_flag", return_value=flag),
            # The serving side re-reads the flag to correct a summary cached under an older one.
            mock.patch("posthog.query_scan.serve.get_query_scan_flag", return_value=flag),
            mock.patch.object(TestQueryRunner, "_calculate", autospec=True, side_effect=calculate),
        ):
            response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, user=user)

        if not expect_summary:
            assert response.query_scan is None
        else:
            assert response.query_scan is not None
            assert (response.query_scan.rows_read, response.query_scan.duration_ms) == (12, 34)

    @parameterized.expand(
        [
            ("flag turned off", None),
            # `log_only` collects the analysis without showing it to anyone.
            ("mode narrowed", _QUERY_SCAN_FLAG_LOG_ONLY),
        ]
    )
    def test_a_cache_hit_drops_the_summary_once_the_flag_stops_showing_it(self, _name, flag_at_read):
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)
        with (
            time_machine.travel(datetime(2023, 2, 4, 13, 37, 42), tick=False),
            mock.patch.object(
                TestQueryRunner, "_calculate", autospec=True, side_effect=_calculate_recording_clickhouse_stats
            ),
        ):
            with (
                mock.patch(
                    "posthog.hogql_queries.query_runner.get_query_scan_flag", return_value=_QUERY_SCAN_FLAG_SHOW
                ),
                mock.patch("posthog.query_scan.serve.get_query_scan_flag", return_value=_QUERY_SCAN_FLAG_SHOW),
            ):
                runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE, user=self.user)
            with (
                mock.patch("posthog.hogql_queries.query_runner.get_query_scan_flag", return_value=flag_at_read),
                mock.patch("posthog.query_scan.serve.get_query_scan_flag", return_value=flag_at_read),
            ):
                response = runner.run(
                    execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE, user=self.user
                )

        assert response.is_cached
        assert response.query_scan is None

    @parameterized.expand(
        [
            ("a real user", True, True),
            ("a shared link viewer", False, False),
        ]
    )
    def test_a_killed_run_is_analyzed_only_for_a_real_user(self, _name, real_user, expect_scan):
        TestQueryRunner = self.setup_test_query_runner_class()
        user = self.user if real_user else _shared_link_user(self.team)

        def calculate_until_clickhouse_gives_up(_self: QueryRunner) -> None:
            # 400 ms is under the flag's 1000 ms floor: a stopped run is analyzed at any duration.
            record(rows_read=90, duration_ms=400.0)
            # The executor records this before the kill; the fake runner stands in for it here.
            active = get_active()
            assert active is not None
            active.record_execution(
                tree=parse_select("select 1"), context=HogQLContext(team_id=self.team.pk), rows_read=90
            )
            raise ClickHouseQueryMemoryLimitExceeded()

        redis_client = mock.Mock()
        redis_client.get.return_value = None
        redis_client.incr.return_value = 1
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)
        with (
            mock.patch(
                "posthog.hogql_queries.query_runner.get_query_scan_flag",
                return_value=QueryScanFlag(mode=QueryScanMode.SHOW, floor_ms=1000, event_ratio=0.1, persons_ratio=0.5),
            ),
            mock.patch("posthog.query_scan.slot.query_cache_raw_client", return_value=redis_client),
            mock.patch("posthog.query_scan.trigger._KINDS_A_PERSON_BUILDS", _KINDS_WITH_THE_TEST_KIND),
            mock.patch("posthog.query_scan.trigger.print_prepared_ast", return_value="SELECT 1"),
            mock.patch("posthog.tasks.query_scan.analyze_query_scan.delay") as delay,
            mock.patch.object(
                TestQueryRunner, "_calculate", autospec=True, side_effect=calculate_until_clickhouse_gives_up
            ),
            self.assertRaises(ClickHouseQueryMemoryLimitExceeded) as raised,
        ):
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, user=user)

        if not expect_scan:
            delay.assert_not_called()
            assert getattr(raised.exception, "query_scan", None) is None
            assert getattr(raised.exception, "cache_key", None) is None
            return
        assert delay.call_count == 1
        assert delay.call_args.kwargs["killed"] is True
        assert len(delay.call_args.kwargs["executions"]) == 1
        assert getattr(raised.exception, "cache_key", None) == runner.get_cache_key()
        assert getattr(raised.exception, "query_scan", None) == {
            "rows_read": 90,
            "duration_ms": 400,
            "killed": True,
            "analysis_requested": True,
        }

    def test_a_killed_run_points_at_the_analysis_another_run_owns(self):
        # A retry of a killed query has the same cache key, so the second kill finds the first
        # one's analysis still running, and says so without reading it.
        TestQueryRunner = self.setup_test_query_runner_class()

        def calculate_until_clickhouse_gives_up(_self: QueryRunner) -> None:
            record(rows_read=90, duration_ms=4000.0)
            raise ClickHouseQueryMemoryLimitExceeded()

        redis_client = mock.Mock()
        redis_client.get.return_value = json.dumps({"pending": True})
        redis_client.incr.return_value = 1
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)
        with (
            mock.patch(
                "posthog.hogql_queries.query_runner.get_query_scan_flag",
                return_value=QueryScanFlag(mode=QueryScanMode.SHOW, floor_ms=1000, event_ratio=0.1, persons_ratio=0.5),
            ),
            mock.patch("posthog.query_scan.slot.query_cache_raw_client", return_value=redis_client),
            mock.patch("posthog.query_scan.trigger._KINDS_A_PERSON_BUILDS", _KINDS_WITH_THE_TEST_KIND),
            mock.patch("posthog.tasks.query_scan.analyze_query_scan.delay") as delay,
            mock.patch.object(
                TestQueryRunner, "_calculate", autospec=True, side_effect=calculate_until_clickhouse_gives_up
            ),
            self.assertRaises(ClickHouseQueryMemoryLimitExceeded) as raised,
        ):
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, user=self.user)

        delay.assert_not_called()
        assert getattr(raised.exception, "query_scan", None) == {
            "rows_read": 90,
            "duration_ms": 4000,
            "killed": True,
            "analysis_requested": True,
        }

    @parameterized.expand([("all time", "all", True), ("a recent range", "-7d", False)])
    def test_the_analysis_knows_when_the_dashboard_chose_all_time(self, _name, date_from, expected):
        TestQueryRunner = self.setup_test_query_runner_class()

        def calculate_over_the_floor(_self):
            record(rows_read=90, duration_ms=4000.0)
            active = get_active()
            assert active is not None
            active.record_execution(
                tree=parse_select("select 1"), context=HogQLContext(team_id=self.team.pk), rows_read=90
            )
            return TheTestBasicQueryResponse(results=[])

        redis_client = mock.Mock()
        redis_client.get.return_value = None
        redis_client.incr.return_value = 1
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)
        with (
            mock.patch("posthog.hogql_queries.query_runner.get_query_scan_flag", return_value=_QUERY_SCAN_FLAG_SHOW),
            mock.patch("posthog.query_scan.slot.query_cache_raw_client", return_value=redis_client),
            mock.patch("posthog.query_scan.trigger._KINDS_A_PERSON_BUILDS", _KINDS_WITH_THE_TEST_KIND),
            mock.patch("posthog.query_scan.trigger.print_prepared_ast", return_value="SELECT 1"),
            mock.patch("posthog.tasks.query_scan.analyze_query_scan.delay") as delay,
            mock.patch.object(TestQueryRunner, "_calculate", autospec=True, side_effect=calculate_over_the_floor),
        ):
            _run_query_runner(
                runner,
                dashboard_filters=DashboardFilter(date_from=date_from),
                variables_override=None,
                execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
                user=self.user,
                query_id=None,
                insight_id=None,
                dashboard_id=None,
                is_query_service=False,
                cache_age_seconds=None,
                pagination_cursor=None,
                analytics_props=None,
                allow_raw_results=False,
            )

        assert delay.call_count == 1
        assert delay.call_args.kwargs["dashboard_all_time"] is expected

    def test_calculate_runs_validators_before_calculation(self):
        TestQueryRunner = self.setup_test_query_runner_class()
        validation_rule = mock.MagicMock()
        validation_rule.validate.side_effect = ValidationError("Validation failed")
        TestQueryRunner.validators = lambda self: (validation_rule,)
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        with mock.patch.object(TestQueryRunner, "_calculate", autospec=True) as mock_calculate:
            with self.assertRaises(ValidationError) as context:
                runner.calculate()

        self.assertIn("Validation failed", str(context.exception))
        validation_rule.validate.assert_called_once_with(runner.validation_context)
        mock_calculate.assert_not_called()

    def test_cached_consumption_identifies_the_producer_and_current_caller(self) -> None:
        Runner = self.setup_test_query_runner_class()
        runner = Runner(query={"some_attr": "warming-consumption"}, team=self.team)
        with mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report:
            with mock.patch("posthog.hogql_queries.query_runner.get_query_tag_value", return_value="warmingV2"):
                first_response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
                produced = report.call_args.args[1]
                runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
                warmer_hit = report.call_args.args[1]
            with mock.patch("posthog.hogql_queries.query_runner.get_query_tag_value", return_value=None):
                runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
                consumed = report.call_args.args[1]
                with time_machine.travel(datetime.now(UTC) + timedelta(hours=1), tick=False):
                    runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
                    replacement = report.call_args.args[1]

        assert replacement["cache_key"] == produced["cache_key"]
        assert replacement["last_refresh"] != produced["last_refresh"]
        assert produced["cache_write_success"] is True
        assert produced["last_refresh"] == first_response.last_refresh.isoformat()
        assert consumed["cache_hit"] is True
        assert consumed["cache_key"] == produced["cache_key"]
        assert consumed["last_refresh"] == produced["last_refresh"]
        assert consumed["calculation_trigger"] == "warmingV2"
        assert consumed["request_trigger"] is None
        assert warmer_hit["request_trigger"] == "warmingV2"

    @parameterized.expand([("warming_run", "warmingV2", 0), ("user_read", None, 1)])
    def test_only_reads_outside_warming_enter_the_read_history(
        self, _name: str, trigger: Optional[str], expected_days: int
    ) -> None:
        Runner = self.setup_test_query_runner_class()
        runner = Runner(query={"some_attr": f"read-history-{_name}"}, team=self.team)
        with mock.patch("posthog.hogql_queries.query_runner.get_query_tag_value", return_value=trigger):
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, insight_id=4242)

        days = days_read_at_this_time(
            team_id=self.team.pk, identifiers=["4242:"], now=datetime.now(UTC) + timedelta(days=1)
        )

        assert days == {"4242:": expected_days}

    @parameterized.expand([("failed_write", LimitContext.QUERY), ("uncached_export", LimitContext.EXPORT)])
    def test_failed_cache_write_is_not_reported_as_a_warmed_version(
        self, _name: str, limit_context: LimitContext
    ) -> None:
        Runner = self.setup_test_query_runner_class()
        runner = Runner(query={"some_attr": "cache-write-failure"}, team=self.team, limit_context=limit_context)
        with (
            mock.patch("posthog.hogql_queries.query_runner.QueryCache.store_result", return_value=False),
            mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report,
        ):
            response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        assert report.call_args.args[1]["cache_write_success"] is False
        assert report.call_args.args[1]["last_refresh"] == response.last_refresh.isoformat()

    def test_fresh_run_reports_its_own_phase_times_on_the_query_executed_event(self) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)
        with mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report:
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            first = report.call_args.args[1]
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            second = report.call_args.args[1]
        assert report.call_args.args[0] == "query executed"
        assert first["cache_hit"] is False
        assert isinstance(first["rate_limiters_ms"], float) and first["rate_limiters_ms"] >= 0
        assert isinstance(first["cache_write_ms"], float) and first["cache_write_ms"] >= 0
        assert second["cache_write_ms"] < round(runner.timings.to_dict()["./cache_write"] * 1000, 2)

    def test_init_with_query_instance(self):
        TestQueryRunner = self.setup_test_query_runner_class()

        runner = TestQueryRunner(query=TheTestQuery(some_attr="bla"), team=self.team)

        self.assertEqual(runner.query, TheTestQuery(some_attr="bla"))

    def test_shared_database_is_reused_and_rebuilt_on_user_change(self):
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        first = runner.shared_database
        assert runner.shared_database is first

        runner.user = self.user
        runner._on_user_changed()
        assert runner.shared_database is not first

    def test_shared_database_first_touch_is_thread_safe(self):
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        build_count = 0

        def slow_build(*args: Any, **kwargs: Any) -> Any:
            nonlocal build_count
            build_count += 1
            # Holds the first build open past the second thread's None check, so an
            # implementation without the lock deterministically builds twice.
            time.sleep(0.05)
            return mock.MagicMock()

        barrier = threading.Barrier(2)
        results: list[Any] = [None, None]
        errors: list[Exception] = []

        def first_touch(index: int) -> None:
            try:
                barrier.wait()
                results[index] = runner.shared_database
            except Exception as e:
                errors.append(e)

        with mock.patch.object(Database, "create_for", side_effect=slow_build):
            threads = [threading.Thread(target=first_touch, args=(index,)) for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert errors == []
        assert build_count == 1
        assert results[0] is results[1]
        timing_keys = [key for key in runner.timings.to_dict() if "build_shared_database" in key]
        assert timing_keys == ["./build_shared_database"]

    def test_shared_database_reuses_runner_access_control_snapshot(self):
        runner = HogQLQueryRunner(query=HogQLQuery(query="select 1"), team=self.team, user=self.user)
        snapshot = runner.user_access_control
        assert snapshot is not None
        assert runner.shared_database.user_access_control is snapshot

    def test_actors_run_rebuilds_shared_state_on_user_change(self):
        other_user = User.objects.create_and_join(self.organization, "other-user@example.com", None)
        preloaded_snapshot = UserAccessControl(user=self.user, team=self.team)
        runner = get_query_runner_or_none(
            query=ActorsQuery(select=["properties.email"]),
            team=self.team,
            user=self.user,
            user_access_control=preloaded_snapshot,
        )
        assert isinstance(runner, ActorsQueryRunner)
        seen: list[tuple[Any, Any]] = []

        def capture(self_runner: ActorsQueryRunner) -> ActorsQueryResponse:
            seen.append((self_runner.shared_database, self_runner.user_access_control))
            return ActorsQueryResponse(results=[], columns=[], hogql="", limit=100, offset=0)

        with mock.patch.object(ActorsQueryRunner, "_calculate", autospec=True, side_effect=capture):
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, user=self.user)
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, user=other_user)

        (first_database, first_snapshot), (second_database, second_snapshot) = seen
        assert first_database is not second_database
        assert first_snapshot is preloaded_snapshot
        assert first_snapshot is not second_snapshot
        assert second_database.user_access_control is second_snapshot

    @parameterized.expand([("alone", False), ("inside_a_batch_sharing_scope", True)])
    def test_shared_database_kill_switch_disables_sharing(self, _name: str, in_batch: bool):
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        with (
            override_instance_config("HOGQL_SHARED_INSIGHT_DATABASE_ENABLED", False),
            sharing_databases(SharedDatabases()) if in_batch else nullcontext(),
        ):
            first = runner.shared_database
            second = runner.shared_database

        assert first is not second
        assert runner.shared_database is runner.shared_database

    def test_init_with_query_dict(self):
        TestQueryRunner = self.setup_test_query_runner_class()

        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        self.assertEqual(runner.query, TheTestQuery(some_attr="bla"))

    @parameterized.expand(
        [
            [
                DataVisualizationNode(source=HogQLQuery(query="SELECT 1")),
                HogQLQuery(query="SELECT 1"),
            ],
            [
                {"kind": "DataVisualizationNode", "source": {"kind": "HogQLQuery", "query": "SELECT 1"}},
                HogQLQuery(query="SELECT 1"),
            ],
            [
                DataTableNode(source=HogQLQuery(query="SELECT 2")),
                HogQLQuery(query="SELECT 2"),
            ],
            [
                {"kind": "DataTableNode", "source": {"kind": "HogQLQuery", "query": "SELECT 2"}},
                HogQLQuery(query="SELECT 2"),
            ],
            [
                InsightVizNode(source=TrendsQuery(series=[EventsNode(event="$pageview")])),
                TrendsQuery(series=[EventsNode(event="$pageview")]),
            ],
            [
                {
                    "kind": "InsightVizNode",
                    "source": {
                        "kind": "TrendsQuery",
                        "series": [{"kind": "EventsNode", "event": "$pageview"}],
                    },
                },
                TrendsQuery(series=[EventsNode(event="$pageview")]),
            ],
        ]
    )
    def test_get_query_runner_uses_source_query_for_wrappers(self, query, expected_source_query):
        runner = get_query_runner(query=query, team=self.team)

        self.assertEqual(runner.query, expected_source_query)

    def test_bi_worksheet_state_does_not_change_executed_query_or_cache(self) -> None:
        source = {"kind": "HogQLQuery", "query": "SELECT 1"}
        first = get_query_runner(
            query={"kind": "BIVisualizationNode", "source": source, "config": {"chartType": "ActionsBar"}},
            team=self.team,
        )
        second = get_query_runner(
            query={"kind": "BIVisualizationNode", "source": source, "config": {"chartType": "ActionsLineGraph"}},
            team=self.team,
        )
        self.assertEqual(first.query, HogQLQuery(query="SELECT 1"))
        self.assertEqual(first.get_cache_key(), second.get_cache_key())

    @override_settings(
        PERSON_ON_EVENTS_OVERRIDE=False,
        PERSON_ON_EVENTS_V2_OVERRIDE=False,
        CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False,
    )
    def test_cache_payload(self):
        TestQueryRunner = self.setup_test_query_runner_class()

        team = Team.objects.create(
            organization=self.organization,
            base_currency=CurrencyCode.USD.value,
        )

        # Basic Revenue Analytics config
        ra_config = team.revenue_analytics_config
        ra_config.events = [REVENUE_ANALYTICS_CONFIG_SAMPLE_EVENT]
        ra_config.save()

        # Basic Marketing Analytics config
        ma_config = team.marketing_analytics_config
        ma_config.sources_map = MARKETING_ANALYTICS_SOURCES_MAP_SAMPLE
        ma_config.save()

        runner = TestQueryRunner(query={"some_attr": "bla", "tags": {"scene": "foo", "productKey": "bar"}}, team=team)
        cache_payload = runner.get_cache_payload()

        # changes to the cache payload have a significant impact, as they'll
        # result in new cache keys, which effectively invalidates our cache.
        # this causes increased load on the cluster and increased cache
        # memory usage (until old cache items are evicted).
        assert cache_payload == {
            "hogql_modifiers": {
                "bounceRatePageViewMode": BounceRatePageViewMode.COUNT_PAGEVIEWS,
                "convertToProjectTimezone": True,
                "inCohortVia": InCohortVia.AUTO,
                "inlineCohortCalculation": InlineCohortCalculation.AUTO,
                "materializationMode": MaterializationMode.LEGACY_NULL_AS_NULL,
                "optimizeJoinedFilters": False,
                "optimizeProjections": True,
                "personsArgMaxVersion": PersonsArgMaxVersion.AUTO,
                "personsOnEventsMode": PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
                "sessionIdPushdown": False,
                "sessionPropertyPreAggregation": False,
                "sessionTableVersion": SessionTableVersion.AUTO,
                "sessionsV2JoinMode": SessionsV2JoinMode.UUID,
                "useMaterializedViews": True,
            },
            "products_modifiers": {
                "marketing_analytics": {
                    "attribution_mode": "last_touch",
                    "attribution_window_days": 90,
                    "base_currency": "USD",
                    "campaign_name_mappings": {},
                    "custom_source_mappings": {},
                    "campaign_field_preferences": {},
                    "costs_dedup_v2": False,
                    "filter_test_accounts": False,
                    "sources_map": {
                        "01977f7b-7f29-0000-a028-7275d1a767a4": {
                            "cost": "cost",
                            "date": "date",
                            "clicks": "clicks",
                            "source": "_metadata_launched_at",
                            "campaign": "campaignname",
                            "currency": "const:USD",
                            "impressions": "impressions",
                        },
                    },
                },
                "revenue_analytics": {
                    "base_currency": "USD",
                    "filter_test_accounts": False,
                    "events": [
                        {
                            "couponProperty": "coupon",
                            "currencyAwareDecimal": False,
                            "eventName": "purchase",
                            "productProperty": "product",
                            "revenueCurrencyProperty": {
                                "property": "currency",
                                "static": None,
                            },
                            "revenueProperty": "revenue",
                            "subscriptionDropoffDays": 45,
                            "subscriptionDropoffMode": "last_event",
                            "subscriptionProperty": "subscription",
                        }
                    ],
                },
                "customer_analytics": {
                    "activity_event": DEFAULT_ACTIVITY_EVENT,
                    "signup_pageview_event": {},
                    "signup_event": {},
                    "subscription_event": {},
                    "payment_event": {},
                },
            },
            "limit_context": LimitContext.QUERY,
            "query": {"kind": "TestQuery", "some_attr": "bla"},
            "query_runner": "TestQueryRunner",
            "team_id": team.id,
            "timezone": "UTC",
            "week_start_day": WeekStartDay.SUNDAY,
            "version": 2,
        }

    def test_cache_payload_degrades_when_product_config_read_fails(self):
        # A DB pool timeout while loading a product config for the cache key must not 500 the whole
        # query; the failing config degrades to a stable marker while the others still resolve.
        TestQueryRunner = self.setup_test_query_runner_class()
        team = Team.objects.create(organization=self.organization, base_currency=CurrencyCode.USD.value)
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=team)

        with mock.patch.object(
            TeamRevenueAnalyticsConfig, "to_cache_key_dict", side_effect=OperationalError("query_wait_timeout")
        ):
            products_modifiers = runner.get_cache_payload()["products_modifiers"]

        assert products_modifiers["revenue_analytics"] == "unavailable"
        assert products_modifiers["customer_analytics"]["signup_event"] == {}

    def test_cache_payload_week_interval(self):
        TestQueryRunner = self.setup_test_query_runner_class()
        team = Team.objects.create(organization=self.organization, week_start_day=WeekStartDay.MONDAY)
        runner = TestQueryRunner(query={"some_attr": "bla", "tags": {"scene": "foo", "productKey": "bar"}}, team=team)
        runner.query_date_range = QueryDateRange(
            team=team, date_range=None, interval=IntervalType.WEEK, now=datetime.now()
        )

        cache_payload = runner.get_cache_payload()
        assert cache_payload["week_start_day"] == WeekStartDay.MONDAY

    def _cache_key_with_fixed_payload_team_id(self, runner: QueryRunner) -> str:
        payload = runner.get_cache_payload()
        payload["team_id"] = 42
        with mock.patch.object(runner, "get_cache_payload", return_value=payload):
            return runner.get_cache_key()

    @parameterized.expand([("new_team", False), ("existing_team", True)])
    @override_settings(
        PERSON_ON_EVENTS_OVERRIDE=False,
        PERSON_ON_EVENTS_V2_OVERRIDE=False,
        CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False,
    )
    def test_cache_key(self, _name: str, existing_team: bool) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()
        team = Team.objects.create(organization=self.organization)
        if existing_team and not Team.objects.filter(pk=42).exists():
            Team.objects.create(pk=42, organization=self.organization)

        runner = TestQueryRunner(query={"some_attr": "bla"}, team=team)

        cache_key = self._cache_key_with_fixed_payload_team_id(runner)
        assert cache_key == f"cache_{team.pk}_13361de10d0c3c79451b288eb57ca1147331e86a8b8e63a0a815adf5a2d7bcbb"

    def test_cache_key_ignores_query_log_tags(self):
        # Query log tags are metadata, so they must never partition the cache. Web
        # analytics warming leans on this: it stamps the applied filter preset's id into
        # tags so it can find the shapes a preset produces, and a tagged query has to keep
        # reading the same cache entry as the untagged one, or every preset user would
        # miss the cache on every load and the warm set would double.
        TestQueryRunner = self.setup_test_query_runner_class()
        team = Team.objects.create(organization=self.organization)

        untagged = TestQueryRunner(query={"some_attr": "bla"}, team=team)
        tagged = TestQueryRunner(query={"some_attr": "bla", "tags": {"presetId": "abc123"}}, team=team)

        assert tagged.get_cache_key() == untagged.get_cache_key()

    @parameterized.expand(
        [
            ("always_ignored", CacheKeyIgnoredField(name="other_attr"), ["a"], ["b"], True),
            (
                "ignored_value_matches_unset",
                CacheKeyIgnoredField(name="other_attr", when_value_in=(["a"],)),
                ["a"],
                None,
                True,
            ),
            (
                "other_value_keeps_its_own_key",
                CacheKeyIgnoredField(name="other_attr", when_value_in=(["a"],)),
                ["b"],
                None,
                False,
            ),
        ]
    )
    def test_cache_key_ignored_fields(
        self,
        _name: str,
        ignored_field: CacheKeyIgnoredField,
        first_value: list[str] | None,
        second_value: list[str] | None,
        shares_key: bool,
    ) -> None:
        class IgnoringQueryRunner(self.setup_test_query_runner_class()):  # type: ignore[misc]
            cache_key_ignored_fields = (ignored_field,)

        team = Team.objects.create(organization=self.organization)

        def cache_key(value: list[str] | None) -> str:
            query: dict[str, Any] = {"some_attr": "bla"}
            if value is not None:
                query["other_attr"] = value
            return IgnoringQueryRunner(query=query, team=team).get_cache_key()

        assert (cache_key(first_value) == cache_key(second_value)) is shares_key

    @override_settings(
        PERSON_ON_EVENTS_OVERRIDE=False,
        PERSON_ON_EVENTS_V2_OVERRIDE=False,
        CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False,
    )
    def test_cache_key_runner_subclass(self):
        TestQueryRunner = self.setup_test_query_runner_class()

        class TestSubclassQueryRunner(TestQueryRunner):  # type: ignore[misc, valid-type]
            pass

        team = Team.objects.create(organization=self.organization)

        runner = TestSubclassQueryRunner(query={"some_attr": "bla"}, team=team)

        cache_key = self._cache_key_with_fixed_payload_team_id(runner)
        assert cache_key == f"cache_{team.pk}_9dcfced89edfbfcd1e0fd380380c7a5e4a9957386fc22172c1b83548a9af6d02"

    @override_settings(
        PERSON_ON_EVENTS_OVERRIDE=False,
        PERSON_ON_EVENTS_V2_OVERRIDE=False,
        CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False,
    )
    def test_cache_key_different_timezone(self):
        TestQueryRunner = self.setup_test_query_runner_class()
        team = Team.objects.create(organization=self.organization)
        team.timezone = "Europe/Vienna"
        team.save()

        runner = TestQueryRunner(query={"some_attr": "bla"}, team=team)

        cache_key = self._cache_key_with_fixed_payload_team_id(runner)
        assert cache_key == f"cache_{team.pk}_580a20072d3930f66666356574843255ba9418ff58cc0fc92d019bf8bf1cf972"

    def test_query_identity_splits_the_query_from_how_it_is_answered(self) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()
        team = self.team

        base = TestQueryRunner(query={"some_attr": "bla"}, team=team).get_query_identity()

        modified = TestQueryRunner(
            query={"some_attr": "bla"}, team=team, modifiers=HogQLQueryModifiers(typeAwareCastSimplification=True)
        ).get_query_identity()
        assert modified.query_hash == base.query_hash
        assert modified.runtime_hash != base.runtime_hash

        team.modifiers = {"typeAwareCastSimplification": True}
        team_modified = TestQueryRunner(query={"some_attr": "bla"}, team=team).get_query_identity()
        assert team_modified.query_hash == base.query_hash
        assert team_modified.runtime_hash != base.runtime_hash
        team.modifiers = None

        exported = TestQueryRunner(
            query={"some_attr": "bla"}, team=team, limit_context=LimitContext.EXPORT
        ).get_query_identity()
        assert exported.query_hash == base.query_hash

        changed = TestQueryRunner(query={"some_attr": "different"}, team=team).get_query_identity()
        assert changed.query_hash != base.query_hash

    def test_cache_hit_and_fresh_events_carry_one_identity(self) -> None:
        runner_class = setup_test_query_runner_class()
        with (
            override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", str(self.team.pk)),
            mock.patch(
                "posthog.hogql_queries.query_runner.create_default_modifiers_for_user", side_effect=_add_user_modifier
            ),
            mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report,
        ):
            runner_class(query={"some_attr": "bla"}, team=self.team, user=self.user).run(
                execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, user=self.user
            )
            fresh_props = report.call_args.args[1]
            runner_class(query={"some_attr": "bla"}, team=self.team, user=self.user).run(
                execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE, user=self.user
            )
            hit_props = report.call_args.args[1]

        assert fresh_props["cache_hit"] is False
        assert hit_props["cache_hit"] is True
        assert hit_props["execution_path"] == "cache_hit"
        assert fresh_props["warehouse_tables_referenced"] == []
        assert hit_props["warehouse_tables_referenced"] is None
        assert fresh_props["saved_queries_referenced"] == []
        assert hit_props["saved_queries_referenced"] is None
        assert fresh_props["direct_connection_source_ids"] == []
        assert hit_props["direct_connection_source_ids"] is None
        assert fresh_props["query_hash"] == hit_props["query_hash"]
        assert fresh_props["runtime_hash"] == hit_props["runtime_hash"]
        assert fresh_props["query"] == hit_props["query"] == {"kind": "TestQuery", "some_attr": "bla"}
        assert fresh_props["modifiers"]["useNewEventsSchema"] is True
        assert hit_props["modifiers"]["useNewEventsSchema"] is True
        assert fresh_props["modifiers"]["typeAwareCastSimplification"] is True
        assert "typeAwareCastSimplification" not in hit_props["modifiers"]
        assert "computed_query_duration_ms" not in hit_props

    def test_fresh_event_carries_clickhouse_counters_with_the_scan_flag_off(self) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team, user=self.user)
        with (
            mock.patch.object(
                TestQueryRunner, "_calculate", autospec=True, side_effect=_calculate_recording_clickhouse_stats
            ),
            mock.patch("posthog.hogql_queries.query_runner.get_query_scan_flag", return_value=None),
            mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report,
        ):
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        props = report.call_args.args[1]
        assert props["cache_hit"] is False
        assert props["clickhouse_rows_read"] == 12
        assert props["clickhouse_query_count"] == 1
        assert props["clickhouse_workload"] == "ONLINE"
        assert props["warehouse_tables_referenced"] == ["table-a", "table-b"]
        assert props["saved_queries_referenced"] == ["view-a"]
        assert props["direct_connection_source_ids"] == ["source-a"]

    @parameterized.expand(
        [
            ("in the calculation", "calculate", "calculate", ClickHouseQueryTimeOut, "query_performance_error"),
            ("with a validation error", "calculate", "calculate", ValidationError, "user_error"),
            ("turned away by a limiter", "limiter", "rate_limiters", ConcurrencyLimitExceeded, "rate_limited"),
            ("in the cache write", "store", "finish", RuntimeError, "error"),
            ("while serving the scan", "serve", "finish", RuntimeError, "error"),
        ]
    )
    def test_a_run_that_raises_sends_one_failure_event_and_no_success_event(
        self, _name: str, where: str, failed_in: str, error_class: type[Exception], error_category: str
    ) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team, user=self.user)

        def calculate_until_clickhouse_gives_up(_self: QueryRunner) -> None:
            record(rows_read=90, duration_ms=400.0, workload="ONLINE")
            raise error_class()

        if where == "calculate":
            failing = mock.patch.object(
                TestQueryRunner, "_calculate", autospec=True, side_effect=calculate_until_clickhouse_gives_up
            )
        elif where == "limiter":
            failing = mock.patch(
                "posthog.clickhouse.client.limit.get_app_org_rate_limiter", side_effect=error_class("over the limit")
            )
        elif where == "store":
            failing = mock.patch.object(QueryCache, "store_result", side_effect=error_class("cache store failed"))
        else:
            failing = mock.patch.object(runner, "_serve_query_scan", side_effect=error_class("scan serve failed"))
        with failing, mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report:
            with self.assertRaises(error_class):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        assert [call.args[0] for call in report.call_args_list] == ["query execution failed"]
        props = report.call_args.args[1]
        assert props["failed_in"] == failed_in
        assert (props["outcome"], props["error_category"]) == ("failed", error_category)
        assert props["error_type"] == error_class.__name__
        assert props["cache_key"] == runner.get_cache_key()
        assert props["query_hash"] == runner.get_query_identity().query_hash
        assert props["query"]["some_attr"] == "bla"
        assert props["failed_after_ms"] >= 0
        if failed_in == "calculate":
            assert (props["clickhouse_rows_read"], props["clickhouse_workload"]) == (90, "ONLINE")
            assert props["query_duration_ms"] is None
        elif failed_in == "rate_limiters":
            assert (props["clickhouse_query_count"], props["query_duration_ms"]) == (0, None)
        else:
            assert isinstance(props["query_duration_ms"], float)

    def test_a_cache_key_variant_reaches_the_key_and_the_runtime_hash_of_a_run(self) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()

        class VariantQueryRunner(TestQueryRunner):  # type: ignore[valid-type,misc]
            def get_cache_key_variant(self) -> str:
                return "_variant"

        plain = TestQueryRunner(query={"some_attr": "bla"}, team=self.team).get_query_identity()
        runner = VariantQueryRunner(query={"some_attr": "bla"}, team=self.team)
        with mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report:
            response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        props = report.call_args.args[1]
        assert response.cache_key.endswith("_variant")
        assert props["query_hash"] == plain.query_hash
        assert props["runtime_hash"] != plain.runtime_hash

    def test_a_response_that_fails_validation_publishes_nothing(self) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team, user=self.user)

        class RejectingResponse:
            def __init__(self, **_kwargs: Any) -> None:
                raise ValueError("invalid response")

        with (
            mock.patch.object(
                TestQueryRunner, "cached_response_type", new_callable=mock.PropertyMock, return_value=RejectingResponse
            ),
            mock.patch.object(QueryCache, "store_result") as store_result,
            mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report,
        ):
            with self.assertRaises(ValueError):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        store_result.assert_not_called()
        assert [call.args[0] for call in report.call_args_list] == ["query execution failed"]
        assert report.call_args.args[1]["failed_in"] == "finish"

    def test_a_failing_report_path_leaves_the_query_error_as_it_was(self) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team, user=self.user)

        with (
            mock.patch.object(TestQueryRunner, "_calculate", side_effect=ValidationError("bad input")),
            mock.patch(
                "posthog.hogql_queries.query_runner.report_user_or_team_action", side_effect=RuntimeError("report")
            ),
            mock.patch("posthog.hogql_queries.query_runner.capture_exception", side_effect=RuntimeError("capture")),
        ):
            with self.assertRaises(ValidationError):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

    def test_cache_payload_omits_object_restrictions_when_unrestricted(self):
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team, user=self.user)

        assert "restricted_objects" not in runner.get_cache_payload()

    @time_machine.travel("2023-02-04T13:37:42Z", tick=False)
    def test_restricted_user_does_not_receive_pre_enforcement_cached_results(self) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        property_definition = PropertyDefinition.objects.create(
            team=self.team, name="$ai_input", type=PropertyDefinition.Type.EVENT
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=property_definition,
            organization_member=self.organization_membership,
            access_level=PropertyAccessLevel.NONE.value,
        )
        runner = self.setup_test_query_runner_class()(query={"some_attr": "bla"}, team=self.team, user=self.user)
        legacy_payload = runner.get_cache_payload()
        legacy_payload.pop("property_access_control_version", None)
        legacy_cache_key = generate_cache_key(self.team.pk, f"query_{to_json(legacy_payload).decode()}")
        now = datetime.now(tz=UTC)
        legacy_response = TheTestCachedBasicQueryResponse(
            results=[["private prompt"]],
            cache_key=legacy_cache_key,
            is_cached=False,
            last_refresh=now,
            next_allowed_client_refresh=now + timedelta(minutes=4),
            timezone=self.team.timezone,
        )
        legacy_cache = QueryCache(team_id=self.team.pk, cache_key=legacy_cache_key)
        assert legacy_cache.store_result(response=legacy_response.model_dump(), target_age=None)
        legacy_entry = legacy_cache.lookup().entry
        assert legacy_entry is not None
        stored_response = legacy_entry.as_full_response()
        assert stored_response is not None
        assert stored_response["results"] == [["private prompt"]]

        response = runner.run(execution_mode=ExecutionMode.CACHE_ONLY_NEVER_CALCULATE)
        assert isinstance(response, CacheMissResponse)

        response = runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
        assert isinstance(response, TheTestCachedBasicQueryResponse)
        assert response.is_cached is False
        assert response.results[0] == ["row", 1, 2, 3]

    @time_machine.travel("2023-02-04T13:37:42Z", tick=False)
    def test_key_planned_before_the_user_is_set_does_not_serve_unrestricted_results(self) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        property_definition = PropertyDefinition.objects.create(
            team=self.team, name="$ai_input", type=PropertyDefinition.Type.EVENT
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=property_definition,
            organization_member=self.organization_membership,
            access_level=PropertyAccessLevel.NONE.value,
        )
        TestQueryRunner = self.setup_test_query_runner_class()
        TestQueryRunner(query={"some_attr": "bla"}, team=self.team).run(
            execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS
        )

        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)
        runner.plan_cache_key()
        response = runner.run(execution_mode=ExecutionMode.CACHE_ONLY_NEVER_CALCULATE, user=self.user)

        assert isinstance(response, CacheMissResponse)

    @mock.patch("django.db.transaction.on_commit")
    def test_cache_response(self, mock_on_commit):
        TestQueryRunner = self.setup_test_query_runner_class()

        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        with time_machine.travel(datetime(2023, 2, 4, 13, 37, 42), tick=False):
            # in cache-only mode, returns cache miss response if uncached
            response = runner.run(execution_mode=ExecutionMode.CACHE_ONLY_NEVER_CALCULATE)
            self.assertIsInstance(response, CacheMissResponse)

            # returns fresh response if uncached
            response = runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, False)
            self.assertEqual(response.last_refresh.isoformat(), "2023-02-04T13:37:42+00:00")
            self.assertEqual(response.next_allowed_client_refresh.isoformat(), "2023-02-04T13:41:42+00:00")

            # returns cached response afterwards
            response = runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, True)

            # return fresh response if refresh requested
            response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, False)

        with time_machine.travel(datetime(2023, 2, 4, 13, 37 + 11, 42), tick=False):
            # returns fresh response if stale
            response = runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, False)
            mock_on_commit.assert_not_called()

        with time_machine.travel(datetime(2023, 2, 4, 13, 37 + 11 + 5, 42), tick=False):
            # returns cached response - does not kick off calculation in the background
            response = runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE)
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, True)
            mock_on_commit.assert_not_called()

        with time_machine.travel(datetime(2023, 2, 4, 13, 37 + 11 + 11, 42), tick=False):
            # returns cached response but kicks off calculation in the background
            response = runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE)
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, True)
            mock_on_commit.assert_called_once()

        with time_machine.travel(datetime(2023, 2, 4, 23, 55, 42), tick=False):
            # returns cached response for extended time
            response = runner.run(execution_mode=ExecutionMode.EXTENDED_CACHE_CALCULATE_ASYNC_IF_STALE)
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, True)
            mock_on_commit.assert_called_once()  # still once

        mock_on_commit.reset_mock()
        with time_machine.travel(datetime(2023, 2, 5, 23, 55, 42), tick=False):
            # returns cached response for extended time but finally kicks off calculation in the background
            response = runner.run(execution_mode=ExecutionMode.EXTENDED_CACHE_CALCULATE_ASYNC_IF_STALE)
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, True)
            mock_on_commit.assert_called_once()

    @mock.patch("django.db.transaction.on_commit")
    def test_recent_cache_calculate_async_if_stale_and_blocking_on_miss(self, mock_on_commit):
        TestQueryRunner = self.setup_test_query_runner_class()

        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        with time_machine.travel(datetime(2023, 2, 4, 13, 37, 42), tick=False):
            # in cache-only mode, returns cache miss response if uncached
            response = runner.run(execution_mode=ExecutionMode.CACHE_ONLY_NEVER_CALCULATE)
            self.assertIsInstance(response, CacheMissResponse)

            response = runner.run(
                execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE_AND_BLOCKING_ON_MISS
            )
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, False)
            self.assertEqual(response.last_refresh.isoformat(), "2023-02-04T13:37:42+00:00")
            self.assertEqual(response.next_allowed_client_refresh.isoformat(), "2023-02-04T13:41:42+00:00")

            # returns cached response afterwards
            response = runner.run(
                execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE_AND_BLOCKING_ON_MISS
            )
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, True)

        with time_machine.travel(datetime(2023, 2, 4, 13, 37 + 11, 42), tick=False):
            # returns fresh response if stale
            response = runner.run(
                execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE_AND_BLOCKING_ON_MISS
            )
            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            # Should kick off the calculation in the background
            self.assertEqual(response.is_cached, True)
            self.assertEqual(response.last_refresh.isoformat(), "2023-02-04T13:37:42+00:00")
            mock_on_commit.assert_called_once()

    @parameterized.expand(
        [
            # The override replaces the subclass staleness policy in both directions: a runner
            # that considers a young cache stale must still serve it within the window, and a
            # runner that pins a long freshness must still recompute past the window.
            ("subclass_stale_within_window_serves_cache", True, timedelta(minutes=11), True),
            ("subclass_fresh_past_window_recomputes", False, timedelta(minutes=31), False),
        ]
    )
    def test_cache_age_override_governs_staleness_over_subclass_policy(
        self,
        _name: str,
        subclass_says_stale: bool,
        cache_age: timedelta,
        expected_is_cached: bool,
    ):
        base = self.setup_test_query_runner_class()

        class OpinionatedQueryRunner(base):  # type: ignore[misc, valid-type]
            def _is_stale(self, last_refresh: Optional[datetime], lazy: bool = False) -> bool:
                return subclass_says_stale

            def cache_target_age(self, last_refresh: Optional[datetime], lazy: bool = False) -> Optional[datetime]:
                return last_refresh + timedelta(hours=24) if last_refresh else None

        start = datetime(2023, 2, 4, 13, 37, 42, tzinfo=UTC)
        with time_machine.travel(start, tick=False):
            OpinionatedQueryRunner(query={"some_attr": "bla"}, team=self.team).run(
                execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
            )

        with time_machine.travel(start + cache_age, tick=False):
            response = OpinionatedQueryRunner(query={"some_attr": "bla"}, team=self.team).run(
                execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
                cache_age_seconds=1800,
            )
        self.assertEqual(response.is_cached, expected_is_cached)

    def test_cache_age_override_not_persisted_on_cache_write(self):
        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        with time_machine.travel(datetime(2023, 2, 4, 13, 37, 42, tzinfo=UTC), tick=False):
            response = runner.run(
                execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
                cache_age_seconds=999,
            )

        # The override governs this request's staleness decision only; the target age written
        # to the cache (served to authenticated viewers and driving cache warming) must stay
        # the runner's default.
        self.assertNotEqual(response.cache_target_age, response.last_refresh + timedelta(seconds=999))
        self.assertEqual(response.cache_target_age, runner.cache_target_age(response.last_refresh))

    def test_modifier_passthrough(self):
        try:
            from posthog.hogql_queries.hogql_query_runner import HogQLQueryRunner

            from ee.clickhouse.materialized_columns.analyze import materialize

            # The column outlives this test otherwise, and every later test on the shard that
            # filters on $browser then snapshots the materialized form
            self.addCleanup(cleanup_materialized_columns)
            materialize("events", "$browser")
        except ModuleNotFoundError:
            # EE not available? Assume we're good
            self.assertEqual(1 + 2, 3)
            return

        runner = HogQLQueryRunner(
            query=HogQLQuery(query="select properties.$browser from events"),
            team=self.team,
            modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.LEGACY_NULL_AS_STRING),
        )
        response = runner.calculate()
        assert response.clickhouse is not None
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert "events_json AS events" in response.clickhouse
            assert "events.properties.`$browser`" in response.clickhouse
            assert "events.`mat_$browser" not in response.clickhouse
        else:
            assert "events.`mat_$browser" in response.clickhouse

        runner = HogQLQueryRunner(
            query=HogQLQuery(query="select properties.$browser from events"),
            team=self.team,
            modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.DISABLED),
        )
        response = runner.calculate()
        assert response.clickhouse is not None
        assert "events.`mat_$browser" not in response.clickhouse

    @parameterized.expand(
        [(raw, change) for raw in (False, True) for change in ("extra_field", "missing_field", "invalid_field")]
    )
    @time_machine.travel("2023-02-04T13:37:42Z", tick=False)
    def test_cached_response_schema_compatibility(self, raw: bool, change: str) -> None:
        runner = self.setup_test_query_runner_class()(query={"some_attr": "bla"}, team=self.team)
        fresh = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        payload = fresh.model_dump()
        payload["results"] = [["cached", 42]]
        payload["future_response_metadata"] = {"version": 2}
        payload["warehouse_suggestions"] = []
        if change == "missing_field":
            del payload["last_refresh"]
        elif change == "invalid_field":
            payload["last_refresh"] = "invalid timestamp"
        cache_manager = QueryCache(team_id=self.team.pk, cache_key=runner.get_cache_key())
        assert cache_manager.store_result(response=payload, target_age=None)

        runner.serve_raw_cached_results = raw
        response = runner.run(execution_mode=ExecutionMode.CACHE_ONLY_NEVER_CALCULATE)

        if change == "extra_field":
            assert isinstance(response, TheTestCachedBasicQueryResponse)
            assert response.is_cached
            results = (
                json.loads(runner.raw_cached_results_bytes) if runner.raw_cached_results_bytes else response.results
            )
            assert results == [["cached", 42]]
            assert response.warehouse_suggestions == []
            assert "future_response_metadata" not in response.model_dump()
        else:
            assert isinstance(response, CacheMissResponse)

    @mock.patch("posthog.hogql_queries.query_runner.QueryCache")
    def test_schema_change_triggers_recalculation(self, mock_query_cache_cls):
        TestQueryRunner = self.setup_test_query_runner_class()
        mock_cache_manager = mock.MagicMock()
        mock_cache_manager.cache_key = "test_cache_key"
        mock_entry = mock.MagicMock()
        mock_entry.as_full_response.return_value = {
            "is_cached": True,
            "invalid_field": "this will cause validation to fail",
            # Missing all the actual required fields like results, last_refresh, etc.
        }
        mock_cache_manager.lookup.return_value.entry = mock_entry
        mock_cache_manager.lookup.return_value.failure = None
        mock_cache_manager.open_failure.return_value = None
        mock_query_cache_cls.return_value = mock_cache_manager
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        with time_machine.travel(datetime(2023, 2, 4, 13, 37, 42), tick=False):
            response = runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)

            self.assertIsInstance(response, TheTestCachedBasicQueryResponse)
            self.assertEqual(response.is_cached, False, "Should get a fresh response, not a cached one")
            self.assertEqual(response.last_refresh.isoformat(), "2023-02-04T13:37:42+00:00")
            mock_cache_manager.lookup.assert_called_once()
            mock_cache_manager.store_result.assert_called_once()

    @parameterized.expand(
        [
            ("success", None, None, 1, 0),
            ("error_result", "error", None, 1, 0),
            ("exception", "raise", ValueError, 0, 1),
        ]
    )
    def test_query_execution_metrics(self, _name, calculate_mode, expected_exception, success_delta, failure_delta):
        from posthog.clickhouse.query_tagging import reset_query_tags
        from posthog.hogql_queries.query_runner import QUERY_EXECUTION_DURATION, QUERY_EXECUTION_TOTAL

        # Sibling tests in this class invoke real HogQL runners that flip
        # `contains_user_hogql` on the ContextVar; reset so we observe "false".
        reset_query_tags()

        TestQueryRunner = self.setup_test_query_runner_class()
        if calculate_mode == "error":
            TestQueryRunner.calculate = lambda self: TheTestBasicQueryResponse(results=[], error="Some error occurred")
        elif calculate_mode == "raise":

            def calculate_raises(self):
                raise ValueError("Query execution failed")

            TestQueryRunner.calculate = calculate_raises
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        before_success = QUERY_EXECUTION_TOTAL.labels(
            query_type="TestQuery", category="success", error_type="none", contains_user_hogql="false"
        )._value.get()
        before_failure = QUERY_EXECUTION_TOTAL.labels(
            query_type="TestQuery", category="error", error_type="ValueError", contains_user_hogql="false"
        )._value.get()
        before_duration_sum = QUERY_EXECUTION_DURATION.labels(query_type="TestQuery")._sum.get()

        if expected_exception:
            with pytest.raises(expected_exception):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        else:
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        assert (
            QUERY_EXECUTION_TOTAL.labels(
                query_type="TestQuery", category="success", error_type="none", contains_user_hogql="false"
            )._value.get()
            - before_success
            == success_delta
        )
        assert (
            QUERY_EXECUTION_TOTAL.labels(
                query_type="TestQuery", category="error", error_type="ValueError", contains_user_hogql="false"
            )._value.get()
            - before_failure
            == failure_delta
        )
        assert QUERY_EXECUTION_DURATION.labels(query_type="TestQuery")._sum.get() > before_duration_sum

    @parameterized.expand([("success_path", None), ("error_path", ValueError)])
    def test_query_execution_metric_labels_with_contains_user_hogql(
        self, _name: str, expected_exception: Optional[type[Exception]]
    ) -> None:
        # Verifies the `contains_user_hogql` label flows from the canonical
        # `QueryTags.contains_user_hogql` tag (set by `tag_contains_user_hogql()`
        # at HogQL parse sites) rather than being recomputed schema-side.
        from posthog.clickhouse.query_tagging import reset_query_tags, tag_contains_user_hogql
        from posthog.hogql_queries.query_runner import QUERY_EXECUTION_TOTAL

        TestQueryRunner = self.setup_test_query_runner_class()

        if expected_exception is None:

            def calculate_tags(self: Any) -> Any:
                tag_contains_user_hogql()
                return TheTestBasicQueryResponse(results=[])

            TestQueryRunner.calculate = calculate_tags
            label_kwargs = {
                "query_type": "TestQuery",
                "category": "success",
                "error_type": "none",
                "contains_user_hogql": "true",
            }
        else:

            def calculate_tags_then_raise(self: Any) -> Any:
                tag_contains_user_hogql()
                raise ValueError("boom")

            TestQueryRunner.calculate = calculate_tags_then_raise
            label_kwargs = {
                "query_type": "TestQuery",
                "category": "error",
                "error_type": "ValueError",
                "contains_user_hogql": "true",
            }

        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)
        # ContextVar persists across tests; reset both before (so we observe a real
        # transition false→true via calculate) and after (so siblings don't see "true").
        reset_query_tags()
        before = QUERY_EXECUTION_TOTAL.labels(**label_kwargs)._value.get()

        try:
            if expected_exception:
                with pytest.raises(expected_exception):
                    runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            else:
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

            assert QUERY_EXECUTION_TOTAL.labels(**label_kwargs)._value.get() - before == 1
        finally:
            reset_query_tags()

    @parameterized.expand(
        [
            (
                "user_access_control_error",
                lambda: UserAccessControlError("query", "viewer", None),
                SloOutcome.SUCCESS,
                "user_error",
                False,
            ),
            ("concurrency_limit_exceeded", ConcurrencyLimitExceeded, SloOutcome.SUCCESS, "rate_limited", False),
            (
                "user_hogql_query_error",
                lambda: QueryError("Can't select a table when a column is expected: postgres_waitlist_entries"),
                SloOutcome.SUCCESS,
                "user_error",
                False,
            ),
            (
                # ClickHouse-raised user-safe error (code 60 = UNKNOWN_TABLE), e.g. a query
                # referencing a deleted warehouse table — must not reach error tracking.
                "user_facing_ch_query_error",
                lambda: ExposedCHQueryError("Unknown table ae_event_people", code=60),
                SloOutcome.SUCCESS,
                "user_error",
                False,
            ),
            (
                # Internal (non-exposed) HogQL errors are server faults and must stay captured.
                "internal_hogql_resolution_error",
                lambda: ResolutionError("Unable to resolve field: ae_event_people"),
                SloOutcome.FAILURE,
                "error",
                True,
            ),
            (
                # Runner-raised user-facing validation (e.g. an experiment metric with no
                # exposures for the control variant yet) — rendered as a 400, must not
                # reach error tracking.
                "drf_validation_error",
                lambda: ValidationError("No exposures for the 'control' variant yet.", code="no_data"),
                SloOutcome.SUCCESS,
                "user_error",
                False,
            ),
            (
                # A technical error a runner converted to a ValidationError for display
                # (chained via `raise ... from`) — must keep failing the SLO and stay captured.
                "validation_error_wrapping_technical_error",
                lambda: _chain(
                    ValidationError("This experiment query is using too much memory.", code="memory_limit_exceeded"),
                    ClickHouseQueryMemoryLimitExceeded(),
                ),
                SloOutcome.FAILURE,
                "query_performance_error",
                True,
            ),
            (
                # A runner that cannot find the row the user asked for — rendered as a 404,
                # so it must not fail the SLO or reach error tracking.
                "drf_not_found",
                lambda: NotFound("No matching fingerprints found"),
                SloOutcome.SUCCESS,
                "user_error",
                False,
            ),
            (
                # A follower whose leader left nothing to serve fails the SLO; the leader's capture and
                # the flight metrics already account for it.
                "query_ran_concurrently",
                QueryRanConcurrently,
                SloOutcome.FAILURE,
                "error",
                False,
            ),
            ("unclassified_value_error", ValueError, SloOutcome.FAILURE, "error", True),
        ]
    )
    def test_run_classifies_slo_error_at_except_boundary(
        self, _name, exception_factory, expected_outcome, expected_error_category, expected_captured
    ):
        TestQueryRunner = self.setup_test_query_runner_class()
        raised_exc = exception_factory()

        def calculate_raises(self):
            raise raised_exc

        TestQueryRunner.calculate = calculate_raises
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        with (
            mock.patch("posthog.slo.context.emit_slo_completed") as mock_emit_slo_completed,
            mock.patch("posthog.hogql_queries.query_runner.capture_exception") as mock_capture_exception,
        ):
            with pytest.raises(type(raised_exc)):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        mock_emit_slo_completed.assert_called_once()
        completed_kwargs = mock_emit_slo_completed.call_args.kwargs
        assert completed_kwargs["properties"].outcome == expected_outcome
        assert completed_kwargs["extra_properties"]["error_category"] == expected_error_category

        # User-input errors (SUCCESS outcome) must not be captured to error tracking; only FAILURE
        # outcomes are. This is what keeps benign HogQL query errors out of error tracking.
        captured = any(call.args and call.args[0] is raised_exc for call in mock_capture_exception.call_args_list)
        assert captured == expected_captured

    def test_query_execution_metrics_not_recorded_on_cache_hit(self):
        from posthog.clickhouse.query_tagging import reset_query_tags
        from posthog.hogql_queries.query_runner import QUERY_EXECUTION_DURATION, QUERY_EXECUTION_TOTAL

        # Sibling tests may have flipped `contains_user_hogql` on the ContextVar.
        reset_query_tags()

        TestQueryRunner = self.setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)

        with time_machine.travel(datetime(2023, 2, 4, 13, 37, 42), tick=False):
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        before_success = QUERY_EXECUTION_TOTAL.labels(
            query_type="TestQuery", category="success", error_type="none", contains_user_hogql="false"
        )._value.get()
        before_failure = QUERY_EXECUTION_TOTAL.labels(
            query_type="TestQuery", category="error", error_type="ValueError", contains_user_hogql="false"
        )._value.get()
        before_duration_sum = QUERY_EXECUTION_DURATION.labels(query_type="TestQuery")._sum.get()

        # Cache is fresh (< 10 min old), so this hits the cache without recalculating
        with time_machine.travel(datetime(2023, 2, 4, 13, 38, 0), tick=False):
            runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)

        assert (
            QUERY_EXECUTION_TOTAL.labels(
                query_type="TestQuery", category="success", error_type="none", contains_user_hogql="false"
            )._value.get()
            == before_success
        )
        assert (
            QUERY_EXECUTION_TOTAL.labels(
                query_type="TestQuery", category="error", error_type="ValueError", contains_user_hogql="false"
            )._value.get()
            == before_failure
        )
        assert QUERY_EXECUTION_DURATION.labels(query_type="TestQuery")._sum.get() == before_duration_sum

    @parameterized.expand(
        [
            ("success", None, None, 1, 0),
            ("error_result", "error", None, 1, 0),
            ("exception", "raise", ValueError, 0, 1),
        ]
    )
    def test_survey_query_execution_metrics(
        self, _name, calculate_mode, expected_exception, success_delta, failure_delta
    ):
        from posthog.hogql_queries.query_runner import SURVEY_QUERY_EXECUTION_DURATION, SURVEY_QUERY_EXECUTION_TOTAL

        TestQueryRunner = self.setup_test_query_runner_class()
        query_labels = {
            "query_type": "TestQuery",
            "query_name": "test_query_name",
        }
        if calculate_mode == "error":
            TestQueryRunner.calculate = lambda self: TheTestBasicQueryResponse(results=[], error="Some error occurred")
        elif calculate_mode == "raise":

            def calculate_raises(self):
                raise ValueError("Query execution failed")

            TestQueryRunner.calculate = calculate_raises

        runner = TestQueryRunner(
            query={
                "some_attr": "bla",
                "tags": {"productKey": "surveys", "scene": "TestScene", "name": "test_query_name"},
            },
            team=self.team,
        )

        before_success = SURVEY_QUERY_EXECUTION_TOTAL.labels(
            **query_labels, category="success", error_type="none"
        )._value.get()
        before_failure = SURVEY_QUERY_EXECUTION_TOTAL.labels(
            **query_labels, category="error", error_type="ValueError"
        )._value.get()
        before_duration_sum = SURVEY_QUERY_EXECUTION_DURATION.labels(**query_labels)._sum.get()

        if expected_exception:
            with pytest.raises(expected_exception):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        else:
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        assert (
            SURVEY_QUERY_EXECUTION_TOTAL.labels(**query_labels, category="success", error_type="none")._value.get()
            - before_success
            == success_delta
        )
        assert (
            SURVEY_QUERY_EXECUTION_TOTAL.labels(**query_labels, category="error", error_type="ValueError")._value.get()
            - before_failure
            == failure_delta
        )
        assert SURVEY_QUERY_EXECUTION_DURATION.labels(**query_labels)._sum.get() > before_duration_sum

    @parameterized.expand(
        [
            ("on", True, True, 2),
            ("turned_off_after_caching", True, False, 1),
            ("off", False, False, 0),
        ]
    )
    @mock.patch("posthog.hogql_queries.utils.event_usage.get_producer")
    def test_property_usage_tracking_follows_its_flag(
        self, _name: str, fresh_flag: bool, cache_hit_flag: bool, expected_payloads: int, mock_get_producer
    ) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()
        query = {
            "some_attr": "bla",
            "other_attr": [{"key": "plan", "type": "person", "value": "pro", "operator": "exact"}],
        }

        def flags(enabled: bool):
            return lambda key, *args, **kwargs: enabled and key == PROPERTY_USAGE_TRACKING_FLAG

        with mock.patch("posthoganalytics.feature_enabled", side_effect=flags(fresh_flag)):
            TestQueryRunner(query=query, team=self.team).run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        with mock.patch("posthoganalytics.feature_enabled", side_effect=flags(cache_hit_flag)):
            response = TestQueryRunner(query=query, team=self.team).run(
                execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
            )
        assert isinstance(response, TheTestCachedBasicQueryResponse)
        self.assertTrue(response.is_cached)

        property_payloads = [
            call.kwargs["data"]
            for call in mock_get_producer.return_value.produce.call_args_list
            if call.kwargs["data"]["app_source"] == "property_usage"
        ]
        self.assertEqual(len(property_payloads), expected_payloads)

    @mock.patch("posthog.hogql_queries.utils.event_usage.get_producer")
    def test_usage_rows_carry_the_source_of_each_run(self, mock_get_producer: mock.MagicMock) -> None:
        TestQueryRunner = self.setup_test_query_runner_class()
        query = {
            "some_attr": "bla",
            "other_attr": [{"key": "plan", "type": "person", "value": "pro", "operator": "exact"}],
        }

        with mock.patch(
            "posthoganalytics.feature_enabled",
            side_effect=lambda key, *args, **kwargs: key == PROPERTY_USAGE_TRACKING_FLAG,
        ):
            TestQueryRunner(query=query, team=self.team).run(
                execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, analytics_props={"source": EventSource.ALERT}
            )
            with tags_context(source="mcp"):
                response = TestQueryRunner(query=query, team=self.team).run(
                    execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
                )
        assert isinstance(response, TheTestCachedBasicQueryResponse)
        assert response.is_cached

        # The fresh run logs first, and the cache hit logs the same definitions again for its own reader.
        payloads = [call.kwargs["data"] for call in mock_get_producer.return_value.produce.call_args_list]
        assert [payload["metric_kind"] for payload in payloads] == ["alert", "mcp"]


class TestSeriesCustomNameCaching(BaseTest):
    @parameterized.expand(
        [
            (
                "renames_series_with_custom_name",
                TrendsQuery(series=[EventsNode(event="$pageview", custom_name="Original Name")]),
                TrendsQuery(series=[EventsNode(event="$pageview", custom_name="Renamed Series")]),
                True,
            ),
            (
                "adds_custom_name_to_series",
                TrendsQuery(series=[EventsNode(event="$pageview")]),
                TrendsQuery(series=[EventsNode(event="$pageview", custom_name="New Name")]),
                True,
            ),
            (
                "removes_custom_name_from_series",
                TrendsQuery(series=[EventsNode(event="$pageview", custom_name="Had Name")]),
                TrendsQuery(series=[EventsNode(event="$pageview")]),
                True,
            ),
            (
                "different_events_produce_different_keys",
                TrendsQuery(series=[EventsNode(event="$pageview")]),
                TrendsQuery(series=[EventsNode(event="$autocapture")]),
                False,
            ),
            (
                "multiple_series_with_different_custom_names",
                TrendsQuery(
                    series=[
                        EventsNode(event="$pageview", custom_name="Series A"),
                        EventsNode(event="$autocapture", custom_name="Series B"),
                    ]
                ),
                TrendsQuery(
                    series=[
                        EventsNode(event="$pageview", custom_name="Renamed A"),
                        EventsNode(event="$autocapture", custom_name="Renamed B"),
                    ]
                ),
                True,
            ),
        ]
    )
    def test_cache_key_for_series_custom_name_changes(
        self,
        _name: str,
        query_a: TrendsQuery,
        query_b: TrendsQuery,
        expect_same_cache_key: bool,
    ):
        runner_a = TrendsQueryRunner(query=query_a, team=self.team)
        runner_b = TrendsQueryRunner(query=query_b, team=self.team)

        cache_key_a = runner_a.get_cache_key()
        cache_key_b = runner_b.get_cache_key()

        if expect_same_cache_key:
            self.assertEqual(cache_key_a, cache_key_b)
        else:
            self.assertNotEqual(cache_key_a, cache_key_b)


class TestSharedInsightsExecutionMode(BaseTest):
    @parameterized.expand(
        [
            # name, execution_mode, expected_mode, expected_cache_age_seconds
            (
                "force_blocking_downgrades_with_staleness_window_threshold",
                ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
                ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
                int(SHARED_FORCE_BLOCKING_STALENESS_WINDOW.total_seconds()),
            ),
            (
                "cache_only_remaps_to_extended_async",
                ExecutionMode.CACHE_ONLY_NEVER_CALCULATE,
                ExecutionMode.EXTENDED_CACHE_CALCULATE_ASYNC_IF_STALE,
                None,
            ),
            (
                "recent_cache_async_passes_through",
                ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE,
                ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE,
                None,
            ),
            (
                "blocking_if_stale_passes_through",
                # Used by the shared-notebook inline query payload builder. Must pass through so
                # cold-cache loads block and return real results — falling back to async would
                # ship a CacheMissResponse to the frontend, which renders the "unsupported node"
                # placeholder until a later reload picks up the warmed cache.
                ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
                ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
                None,
            ),
        ]
    )
    def test_shared_insights_execution_mode(
        self,
        _name: str,
        execution_mode: ExecutionMode,
        expected_mode: ExecutionMode,
        expected_cache_age_seconds: int | None,
    ) -> None:
        result_mode, cache_age_seconds = shared_insights_execution_mode(execution_mode)
        self.assertEqual(result_mode, expected_mode)
        self.assertEqual(cache_age_seconds, expected_cache_age_seconds)

    @parameterized.expand([("shared_link_viewer", True), ("member", False)])
    @mock.patch("posthog.hogql_queries.query_runner.enqueue_process_query_task")
    def test_async_calculation_carries_the_share_for_a_shared_link_viewer(
        self, _name: str, is_shared_viewer: bool, mock_enqueue: mock.MagicMock
    ) -> None:
        sharing_configuration = SharingConfiguration.objects.create(team=self.team, enabled=True)
        user = SharedLinkUser(sharing_configuration) if is_shared_viewer else self.user
        runner = setup_test_query_runner_class()(query={"some_attr": "bla"}, team=self.team)

        runner.enqueue_async_calculation(cache_manager=mock.MagicMock(), user=user)

        expected = sharing_configuration.pk if is_shared_viewer else None
        assert mock_enqueue.call_args.kwargs["sharing_configuration_id"] == expected

    @parameterized.expand([("shared_link_viewer", True), ("member", False)])
    @mock.patch("posthog.hogql_queries.query_runner.get_query_status")
    @mock.patch("posthog.hogql_queries.query_runner.enqueue_process_query_task")
    def test_a_shared_link_viewer_enqueues_and_polls_its_own_run(
        self, _name: str, is_shared_viewer: bool, mock_enqueue: mock.MagicMock, mock_get_status: mock.MagicMock
    ) -> None:
        sharing_configuration = SharingConfiguration.objects.create(team=self.team, enabled=True)
        user = SharedLinkUser(sharing_configuration) if is_shared_viewer else self.user
        runner = setup_test_query_runner_class()(query={"some_attr": "bla"}, team=self.team)
        cache_manager = mock.MagicMock(cache_key="the_cache_key")

        runner.enqueue_async_calculation(cache_manager=cache_manager, user=user)
        runner.get_async_query_status(cache_key="the_cache_key", user=user)

        expected = f"the_cache_key-shared-link:{sharing_configuration.pk}" if is_shared_viewer else "the_cache_key"
        # The run it starts and the run it looks up are the same one, never a member's run of the query.
        assert mock_enqueue.call_args.kwargs["query_id"] == expected
        assert mock_get_status.call_args.kwargs["query_id"] == expected

    @mock.patch("posthog.hogql_queries.query_runner.enqueue_process_query_task")
    def test_async_payload_pins_the_resolved_events_table(self, mock_enqueue: mock.MagicMock) -> None:
        with override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True):
            direct = HogQLQueryRunner(query=HogQLQuery(query="SELECT 1"), team=self.team)
            direct.query = direct.query.model_copy(update={"connectionId": "direct"})
            with mock.patch.object(HogQLQueryRunner, "_validate_direct_connection"):
                direct.enqueue_async_calculation(cache_manager=mock.MagicMock(), user=self.user)
                assert "modifiers" not in mock_enqueue.call_args.kwargs["query_json"]
                assert "useNewEventsSchema" not in direct.get_cache_payload()["hogql_modifiers"]
            runner = HogQLQueryRunner(query=HogQLQuery(query="SELECT 1"), team=self.team)
            runner.enqueue_async_calculation(cache_manager=mock.MagicMock(), user=self.user)
        with override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False):
            worker = HogQLQueryRunner(query=mock_enqueue.call_args.kwargs["query_json"], team=self.team)
            runner.enqueue_async_calculation(cache_manager=mock.MagicMock(), user=self.user)
            legacy = HogQLQueryRunner(query=HogQLQuery(query="SELECT 1"), team=self.team)
            legacy.enqueue_async_calculation(cache_manager=mock.MagicMock(), user=self.user)
        with override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True):
            legacy_worker = HogQLQueryRunner(query=mock_enqueue.call_args.kwargs["query_json"], team=self.team)

        assert worker.modifiers.useNewEventsSchema is True
        assert worker.get_cache_key() == runner.get_cache_key()
        assert legacy_worker.modifiers.useNewEventsSchema is False
        assert legacy_worker.get_cache_key() == legacy.get_cache_key()
        assert legacy.get_cache_key() != runner.get_cache_key()
        assert "useNewEventsSchema" not in legacy.get_cache_payload()["hogql_modifiers"]

    @mock.patch("posthog.hogql_queries.query_runner.enqueue_process_query_task")
    def test_async_payload_drops_null_fields_that_an_older_worker_rejects(self, mock_enqueue: mock.MagicMock) -> None:
        query = HogQLQuery(
            query="SELECT 1",
            filters=HogQLFilters(),
            modifiers=HogQLQueryModifiers(optimizeProjections=False),
        )
        runner = HogQLQueryRunner(query=query, team=self.team)

        runner.enqueue_async_calculation(cache_manager=mock.MagicMock(), user=self.user)

        query_json = mock_enqueue.call_args.kwargs["query_json"]
        assert query_json["modifiers"]["optimizeProjections"] is False
        assert None not in query_json["modifiers"].values()
        assert query_json["filters"] == {}
        assert None not in query_json.values()
        worker = HogQLQueryRunner(query=query_json, team=self.team)
        assert worker.get_cache_key() == runner.get_cache_key()


@pytest.mark.ee
class TestQueryRunnerAccessControlFingerprint(BaseTest):
    """The HogQL cache key must partition on object- and resource-level access control, otherwise
    two users with different visibility could share a cached (filtered) result."""

    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        # Object/resource AC only applies to non-admins.
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

    def tearDown(self):
        super().tearDown()
        cache.clear()

    RUNNER_BASES = [("analytics", AnalyticsQueryRunner), ("ctx", QueryRunnerWithHogQLContext)]

    def _runner(self, user, base=QueryRunnerWithHogQLContext, queried_resources=None):
        # `queried_resources` is the result we want the fingerprint to compute; pick a query that
        # produces it: an unparseable query reads as None (fail closed), "select 1" reads no AC table.
        query = HogQLQuery(query="select from from" if queried_resources is None else "select 1")

        class _Runner(base):  # type: ignore[valid-type, misc]  # base is a runtime-parameterized class
            query: HogQLQuery
            cached_response: TheTestCachedBasicQueryResponse

            def _calculate(self):
                return TheTestBasicQueryResponse(results=[])

            def to_query(self) -> ast.SelectQuery:
                return ast.SelectQuery(select=[])

            def _refresh_frequency(self) -> timedelta:
                return timedelta(minutes=4)

            def _is_stale(self, last_refresh, lazy: bool = False, *args, **kwargs) -> bool:
                return False

        return _Runner(query=query, team=self.team, user=user)

    def _ac(self, resource, resource_id=None, access_level="none", organization_member=None):
        ac, _ = AccessControl.objects.get_or_create(
            team=self.team, resource=resource, resource_id=resource_id, organization_member=organization_member
        )
        ac.access_level = access_level
        ac.save()
        return ac

    @parameterized.expand(RUNNER_BASES)
    def test_resource_grant_changes_cache_key(self, _name, base):
        self._ac(resource="notebook", access_level="none")
        key_denied = self._runner(self.user, base).get_cache_key()

        self._ac(resource="notebook", access_level="editor")
        key_granted = self._runner(self.user, base).get_cache_key()

        assert key_denied != key_granted

    def test_unknown_query_resources_preserve_project_key_scopes(self):
        from posthog.auth import ProjectSecretAPIKeyUser
        from posthog.models.project_secret_api_key import ProjectSecretAPIKey

        narrow_user = ProjectSecretAPIKeyUser(ProjectSecretAPIKey(team=self.team, scopes=["endpoint:read"]))
        wide_user = ProjectSecretAPIKeyUser(
            ProjectSecretAPIKey(team=self.team, scopes=["endpoint:read", "feature_flag:read"])
        )
        narrow = self._runner(narrow_user)
        wide = self._runner(wide_user)
        assert "feature_flag" in narrow.get_cache_payload()["restricted_resources"]
        assert "feature_flag" not in wide.get_cache_payload()["restricted_resources"]
        assert narrow.get_cache_key() != wide.get_cache_key()

    @parameterized.expand(RUNNER_BASES)
    def test_fingerprint_covers_scopes_outside_the_legacy_resource_list(self, _name, base):
        # System tables declare access_scopes (e.g. batch_export, alert, annotation) that the old
        # hand-maintained blocked_resources tuple missed - a deny removed the table from the schema
        # but left the cache key unchanged. blocked_resources is now derived from the actual rows,
        # so any denied scope must show up in the fingerprint.
        scopes = {"batch_export", "alert", "annotation"}
        for scope in scopes:
            self._ac(resource=scope, access_level="none")
        restricted = set(self._runner(self.user, base).get_cache_payload().get("restricted_resources") or [])
        assert scopes <= restricted

    @parameterized.expand(RUNNER_BASES)
    def test_object_grant_changes_cache_key(self, _name, base):
        from products.notebooks.backend.models import Notebook

        # Resource-level access granted so we isolate the object-level effect.
        self._ac(resource="notebook", access_level="editor")
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, title="N")

        blocking_ac = self._ac(
            resource="notebook",
            resource_id=str(notebook.id),
            access_level="none",
            organization_member=self.organization_membership,
        )
        runner = self._runner(self.user, base)
        assert "restricted_objects" in runner.get_cache_payload()
        key_blocked = runner.get_cache_key()

        blocking_ac.delete()
        key_unblocked = self._runner(self.user, base).get_cache_key()

        assert key_blocked != key_unblocked

    @parameterized.expand(RUNNER_BASES)
    def test_admin_has_no_restrictions_but_userless_fails_closed(self, _name, base):
        self._ac(resource="notebook", access_level="none")

        # Org admin bypasses object/resource AC - no restriction keys, so they share the
        # unrestricted cache partition.
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        admin_payload = self._runner(self.user, base).get_cache_payload()
        assert "restricted_objects" not in admin_payload
        assert "restricted_resources" not in admin_payload

        # Userless runs fail-closed (see no system.* tables), so they must partition separately
        # from the admin's unrestricted result.
        no_user_payload = self._runner(None, base).get_cache_payload()
        assert no_user_payload["restricted_resources"] == ["*"]
        assert self._runner(None, base).get_cache_key() != self._runner(self.user, base).get_cache_key()

    @parameterized.expand(
        [
            ("notebooks", "notebook"),
            ("_account_tagged_items", "account"),
            ("_account_resource_notebooks", "account"),
            ("_ticket_tagged_items", "ticket"),
            ("_ticket_assignments", "ticket"),
            ("_ticket_assignee_roles", "ticket"),
            ("_task_public_channels", "task"),
            ("_task_public_slack_tasks", "task"),
        ]
    )
    def test_hogql_query_runner_partitions_cache_on_access_control(self, table: str, scope: str) -> None:
        # Raw HogQL is the only way to reach access-controlled system.* tables.
        query = {"kind": "HogQLQuery", "query": f"select * from system.{table}"}

        resource = "customer_analytics" if scope == "account" else scope
        self._ac(resource=resource, access_level="none")
        denied_runner = HogQLQueryRunner(query=query, team=self.team, user=self.user)
        assert scope in (denied_runner.get_cache_payload().get("restricted_resources") or [])
        key_denied = denied_runner.get_cache_key()

        self._ac(resource=resource, access_level="editor")
        key_granted = HogQLQueryRunner(query=query, team=self.team, user=self.user).get_cache_key()

        assert key_denied != key_granted

    def test_userless_trace_read_does_not_share_a_denied_members_cache_key(self) -> None:
        query = {"kind": "HogQLQuery", "query": "select uuid from posthog.trace_spans"}
        userless_runner = HogQLQueryRunner(query=query, team=self.team, user=None)
        assert "restricted_resources" not in userless_runner.get_cache_payload()

        self._ac(resource="tracing", access_level="none")
        key_denied = HogQLQueryRunner(query=query, team=self.team, user=self.user).get_cache_key()

        assert key_denied != userless_runner.get_cache_key()

    def test_entry_cached_before_system_reads_were_recorded_is_judged_from_its_query(self) -> None:
        query = HogQLQuery(query="select short_id from system.notebooks")
        # Entries from before system reads were recorded carry the old key, without the system tables they read.
        before_system_reads = staticmethod(lambda response, _scopes: {**response, "_read_scopes": []})
        with (
            mock.patch("posthog.hogql.query.sync_execute", return_value=([], [("short_id", "String")])),
            # Stands in for an indirect read the name-based fingerprint misses, so both runs share one key.
            mock.patch("posthog.hogql_queries.query_runner.queried_access_controlled_resources", return_value=set()),
        ):
            with mock.patch.object(QueryRunner, "_with_read_scopes", before_system_reads):
                get_query_runner(query, self.team, user=self.user).run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            self._ac(resource="notebook", access_level="none")
            with self.assertRaises(TableAccessDeniedError):
                get_query_runner(query, self.team, user=self.user).run(
                    ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
                )

    def test_entry_under_the_old_key_keeps_the_product_scopes_it_recorded(self) -> None:
        query = HogQLQuery(query="select event from events")
        # The old entry recorded `tracing` for a read the query text doesn't name, such as a warehouse lazy join.
        before_system_reads = staticmethod(lambda response, _scopes: {**response, "_read_scopes": ["tracing"]})
        key = ProjectSecretAPIKey.objects.create(
            team=self.team, label="no tracing", secure_value="sha256$" + "e" * 64, scopes=["query:read"]
        )
        with (
            mock.patch("posthog.hogql.query.sync_execute", return_value=([], [("event", "String")])),
            mock.patch("posthog.hogql_queries.query_runner.queried_access_controlled_resources", return_value=set()),
        ):
            with mock.patch.object(QueryRunner, "_with_read_scopes", before_system_reads):
                warm = get_query_runner(query, self.team, user=self.user)
                warm.run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            principal: Any = ProjectSecretAPIKeyUser(key)
            runner = get_query_runner(query, self.team, user=principal)
            assert runner.get_cache_key() == warm.get_cache_key()
            response = runner.run(ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)

        assert not getattr(response, "is_cached", False)

    @parameterized.expand(
        [("tracing_none_member",), ("secret_key_without_tracing",), ("share_link",), ("tracing_viewer",)]
    )
    def test_cached_trace_read_is_served_only_to_a_tracing_reader(self, kind: str) -> None:
        query = HogQLQuery(query="select name from posthog.trace_spans")
        with (
            mock.patch("posthog.hogql.query.sync_execute", return_value=([], [("name", "String")])),
            # Stands in for an indirect read the name-based fingerprint misses, so every principal shares one key.
            mock.patch("posthog.hogql_queries.query_runner.queried_access_controlled_resources", return_value=set()),
        ):
            warm = get_query_runner(query, self.team, user=self.user)
            warm.run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

            self._ac(resource="tracing", access_level="viewer" if kind == "tracing_viewer" else "none")
            principal: Any = self.user
            if kind == "secret_key_without_tracing":
                key = ProjectSecretAPIKey.objects.create(
                    team=self.team, label="no tracing", secure_value="sha256$" + "f" * 64, scopes=["query:read"]
                )
                principal = ProjectSecretAPIKeyUser(key)
            elif kind == "share_link":
                principal = SharedLinkUser(SharingConfiguration.objects.create(team=self.team, enabled=True))
            runner = get_query_runner(query, self.team, user=principal)
            # A member without tracing gets their own key from the product partition, so only the others share it.
            if kind != "tracing_none_member":
                assert runner.get_cache_key() == warm.get_cache_key()

            if kind == "tracing_viewer":
                response = runner.run(ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
                assert isinstance(response, CachedHogQLQueryResponse) and response.is_cached
            else:
                with self.assertRaises(TableAccessDeniedError):
                    runner.run(ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)

    @parameterized.expand([("legacy_entry", True), ("marked_entry", False)])
    def test_custom_name_restore_does_not_rewrite_a_legacy_entry(self, _name: str, legacy: bool) -> None:
        runner = self._runner(self.user, queried_resources=set())
        unmarked = mock.patch.object(QueryRunner, "_with_read_scopes", staticmethod(lambda response, _scopes: response))
        with unmarked if legacy else nullcontext():
            runner.run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        with mock.patch.object(
            type(runner),
            "apply_series_custom_names",
            side_effect=lambda response: (response.model_copy(update={"results": ["renamed"]}), True),
        ):
            response = runner.run(ExecutionMode.CACHE_ONLY_NEVER_CALCULATE)
            assert response.is_cached
            assert response.results == ["renamed"]

        entry = QueryCache(team_id=self.team.pk, cache_key=runner.get_cache_key()).lookup().entry
        assert entry is not None
        stored = entry.as_full_response()
        assert stored is not None
        assert stored["results"] == ([] if legacy else ["renamed"])
        assert (CACHE_ENTRY_READ_SCOPES_KEY not in stored) == legacy

    def test_unanalysable_entry_under_the_old_key_is_held_to_system_tables(self) -> None:
        runner = self._runner(self.user, queried_resources=None)
        before_system_reads = staticmethod(lambda response, _scopes: {**response, "_read_scopes": []})
        with mock.patch.object(QueryRunner, "_with_read_scopes", before_system_reads):
            runner.run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        self._ac(resource="notebook", access_level="none")

        response = runner.run(ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)

        assert not getattr(response, "is_cached", False)

    def test_entry_keeps_product_scopes_under_the_old_key_for_older_workers(self) -> None:
        stored = QueryRunner._with_read_scopes({"results": []}, ["tracing", "system.notebooks"])
        assert stored[CACHE_ENTRY_READ_SCOPES_KEY] == ["system.notebooks", "tracing"]
        # A worker from before the rename reads only this key, and only knows product scopes.
        assert stored["_read_scopes"] == ["tracing"]

    @parameterized.expand([("marked_entry", False), ("legacy_entry", True)])
    def test_a_served_trace_hit_labels_whatever_publishes_it(self, _name, legacy: bool) -> None:
        query = HogQLQuery(query="select name from posthog.trace_spans")
        unmarked = mock.patch.object(QueryRunner, "_with_read_scopes", staticmethod(lambda response, _scopes: response))
        with mock.patch("posthog.hogql.query.sync_execute", return_value=([], [("name", "String")])):
            with unmarked if legacy else nullcontext():
                get_query_runner(query, self.team, user=self.user).run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            # A single-flight follower or an outer runner serves the leader's entry without resolving a table.
            with read_posthog_table_scopes() as read_scopes:
                response = get_query_runner(query, self.team, user=self.user).run(
                    ExecutionMode.CACHE_ONLY_NEVER_CALCULATE
                )

        assert isinstance(response, CachedHogQLQueryResponse) and response.is_cached
        assert read_scopes == {"tracing"}

    def test_unused_trace_join_does_not_mark_events_results_as_trace_reads(self) -> None:
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="properties.$trace_id",
            joining_table_name="posthog.trace_spans",
            joining_table_key="trace_id",
            field_name="trace",
        )
        query = HogQLQuery(query="select count() from events")
        with mock.patch("posthog.hogql.query.sync_execute", return_value=([[0]], [("count()", "UInt64")])):
            get_query_runner(query, self.team, user=self.user).run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

            with credential_denied_scopes(["tracing"]):
                response = get_query_runner(query, self.team, user=self.user).run(
                    ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
                )

        assert isinstance(response, CachedHogQLQueryResponse) and response.is_cached

    @parameterized.expand([(False, False), (True, False), (True, True)])
    def test_default_denied_resource_partitions_cache(self, access_control, unknown_resources):
        if not access_control:
            self.organization.available_product_features = []
        self.organization.save()
        query = {
            "kind": "HogQLQuery",
            "query": "select (" if unknown_resources else "select * from system.data_deletion_requests",
            "tags": {"name": "("},
        }

        member_key = HogQLQueryRunner(query=query, team=self.team, user=self.user).get_cache_key()

        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        admin_key = HogQLQueryRunner(query=query, team=self.team, user=self.user).get_cache_key()

        assert member_key != admin_key

    @parameterized.expand(RUNNER_BASES)
    def test_query_reading_no_access_controlled_tables_shares_cache(self, _name, base):
        # A query that reads no access-controlled table is principal-independent: a denied user, a
        # granted user, and userless cache warming must all land in the same (unpartitioned) entry.
        self._ac(resource="notebook", access_level="none")
        payload = self._runner(self.user, base, queried_resources=set()).get_cache_payload()
        assert "restricted_resources" not in payload
        assert "restricted_objects" not in payload

        shared_key = self._runner(self.user, base, queried_resources=set()).get_cache_key()
        assert self._runner(None, base, queried_resources=set()).get_cache_key() == shared_key

    def test_no_access_controlled_tables_reads_access_control_once(self):
        # A query that reads no access-controlled table skips the object preload. It still reads the rules
        # once, because a member's missing product access (logs, tracing, metrics) is always in the key.
        self._ac(resource="notebook", access_level="none")
        runner = self._runner(self.user, AnalyticsQueryRunner, queried_resources=set())
        with CaptureQueriesContext(connection) as ctx:
            runner.get_cache_key()
        ac_queries = [q["sql"] for q in ctx.captured_queries if "ee_accesscontrol" in q["sql"]]
        assert len(ac_queries) == 1, ac_queries

    @parameterized.expand(
        [
            ("warehouse table", "select * from warehouse_orders", set(), True),
            (
                "system table with the source scope",
                "select * from system.data_warehouse_sources",
                {"external_data_source"},
                False,
            ),
            ("saved view over a system table", "select * from notebook_view", {"notebook"}, False),
            (
                "system table with a warehouse scope",
                "select * from system.data_modeling_views",
                {"warehouse_view"},
                False,
            ),
            (
                "saved view over a system table with a warehouse scope",
                "select * from tables_view",
                {"warehouse_table"},
                False,
            ),
        ]
    )
    def test_shared_link_viewer_partitions_only_on_scopes_a_table_carries(
        self, _name, sql, expected_restricted, same_key_as_user
    ):
        # A shared-link viewer bypasses warehouse access control, so on a synced table it shares the unrestricted
        # user's entry, while a system table it cannot read, directly or through a view, keeps it on its own.
        DataWarehouseTable.objects.create(
            team=self.team,
            name="warehouse_orders",
            format="Parquet",
            url_pattern="https://bucket.s3/data/*",
            columns={},
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="notebook_view",
            query={"kind": "HogQLQuery", "query": "select * from system.notebooks"},
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="tables_view",
            query={"kind": "HogQLQuery", "query": "select name from system.data_warehouse_tables"},
        )
        query = {"kind": "HogQLQuery", "query": sql}
        shared_runner = HogQLQueryRunner(query=query, team=self.team, user=_shared_link_user(self.team))
        user_runner = HogQLQueryRunner(query=query, team=self.team, user=self.user)

        restricted = set(shared_runner.get_cache_payload().get("restricted_resources") or [])
        assert restricted == expected_restricted
        assert (shared_runner.get_cache_key() == user_runner.get_cache_key()) == same_key_as_user

    def test_hogql_fingerprint_partitions_only_on_queried_tables(self):
        # Two denied resources, but the query only reads notebooks - so only that scope partitions.
        self._ac(resource="notebook", access_level="none")
        self._ac(resource="survey", access_level="none")
        query = {"kind": "HogQLQuery", "query": "select * from system.notebooks"}
        runner = HogQLQueryRunner(query=query, team=self.team, user=self.user)

        restricted = set(runner.get_cache_payload().get("restricted_resources") or [])
        assert "notebook" in restricted  # queried and denied
        assert "survey" not in restricted  # denied but not read by the query

    def test_resource_deny_on_parent_partitions_inherited_child_table(self):
        # system.accounts uses the "account" scope, which inherits from "customer_analytics".
        # A deny on the parent must still partition a query that reads the child table - otherwise the
        # schema filter denies it but the cache key doesn't, and a denied user gets a cached result.
        self._ac(resource="customer_analytics", access_level="none")
        query = {"kind": "HogQLQuery", "query": "select * from system.accounts"}
        runner = HogQLQueryRunner(query=query, team=self.team, user=self.user)

        restricted = set(runner.get_cache_payload().get("restricted_resources") or [])
        assert "account" in restricted  # denied via the inherited parent customer_analytics

    def test_querying_access_controlled_tables_issues_one_preload(self):
        # has_resource_access (incl. the inheritance recursion account -> customer_analytics) resolves
        # against the in-memory preload, so reading several access-controlled tables still issues exactly
        # one ee_accesscontrol query - no per-scope N+1.
        self._ac(resource="customer_analytics", access_level="none")
        self._ac(resource="notebook", access_level="none")
        query = {"kind": "HogQLQuery", "query": "select * from system.accounts, system.notebooks, system.surveys"}
        runner = HogQLQueryRunner(query=query, team=self.team, user=self.user)

        with CaptureQueriesContext(connection) as ctx:
            runner.get_cache_key()

        ac_queries = [q["sql"] for q in ctx.captured_queries if "ee_accesscontrol" in q["sql"]]
        assert len(ac_queries) == 1, ac_queries

    def test_object_level_deny_on_queried_resource_partitions_cache(self):
        from products.notebooks.backend.models import Notebook

        # Resource-level access granted so we isolate the object-level effect.
        self._ac(resource="notebook", access_level="editor")
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, title="N")
        query = {"kind": "HogQLQuery", "query": "select * from system.notebooks"}
        key_unblocked = HogQLQueryRunner(query=query, team=self.team, user=self.user).get_cache_key()

        # Deny this specific notebook object - the query reads notebooks, so it must partition.
        self._ac(
            resource="notebook",
            resource_id=str(notebook.id),
            access_level="none",
            organization_member=self.organization_membership,
        )
        runner = HogQLQueryRunner(query=query, team=self.team, user=self.user)
        assert runner.get_cache_payload().get("restricted_objects", {}).get("notebook") == [str(notebook.id)]
        assert runner.get_cache_key() != key_unblocked

    def test_object_level_deny_on_unqueried_resource_is_ignored(self):
        from products.notebooks.backend.models import Notebook

        # Deny a specific notebook object, but the query reads surveys - the deny is irrelevant.
        self._ac(resource="notebook", access_level="editor")
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, title="N")
        self._ac(
            resource="notebook",
            resource_id=str(notebook.id),
            access_level="none",
            organization_member=self.organization_membership,
        )

        query = {"kind": "HogQLQuery", "query": "select * from system.surveys"}
        payload = HogQLQueryRunner(query=query, team=self.team, user=self.user).get_cache_payload()
        assert "restricted_objects" not in payload  # notebook object deny doesn't touch a surveys query

    def test_canvas_object_deny_partitions_an_activity_logs_query(self):
        # `system.activity_logs` limits Canvas rows to the canvases in `system.canvases`, so two users
        # with identical activity-log access but different canvas grants must land in different cache
        # entries - otherwise the restricted one replays the other's Canvas activity rows on a hit.
        other_user = self._create_user("other@posthog.com")
        other_membership = other_user.organization_memberships.get(organization=self.organization)
        canvas_id = "018f0000-0000-0000-0000-0000000000ca"
        self._ac(
            resource="canvas",
            resource_id=canvas_id,
            access_level="none",
            organization_member=other_membership,
        )

        query = {"kind": "HogQLQuery", "query": "select * from system.activity_logs"}
        unrestricted = HogQLQueryRunner(query=query, team=self.team, user=self.user)
        restricted = HogQLQueryRunner(query=query, team=self.team, user=other_user)

        assert "restricted_objects" not in unrestricted.get_cache_payload()
        assert restricted.get_cache_payload()["restricted_objects"] == {"canvas": [canvas_id]}
        assert restricted.get_cache_key() != unrestricted.get_cache_key()

    def test_object_grants_under_a_denied_resource_partition_cache(self):
        # Both users are denied notebooks at the resource level and see only what they were granted,
        # so neither has a deny set to partition on - without the allowlist in the fingerprint they
        # would share one entry and be served each other's notebook.
        from products.notebooks.backend.models import Notebook

        other_user = self._create_user("other@posthog.com")
        other_membership = other_user.organization_memberships.get(organization=self.organization)
        mine = Notebook.objects.create(team=self.team, created_by=self.user, title="Mine")
        theirs = Notebook.objects.create(team=self.team, created_by=other_user, title="Theirs")

        self._ac(resource="notebook", access_level="none")
        self._ac(
            resource="notebook",
            resource_id=str(mine.id),
            access_level="viewer",
            organization_member=self.organization_membership,
        )
        self._ac(
            resource="notebook",
            resource_id=str(theirs.id),
            access_level="viewer",
            organization_member=other_membership,
        )

        query = {"kind": "HogQLQuery", "query": "select * from system.notebooks"}
        my_runner = HogQLQueryRunner(query=query, team=self.team, user=self.user)
        their_runner = HogQLQueryRunner(query=query, team=self.team, user=other_user)

        assert my_runner.get_cache_payload()["allowlisted_objects"] == {"notebook": [str(mine.id)]}
        assert their_runner.get_cache_payload()["allowlisted_objects"] == {"notebook": [str(theirs.id)]}
        assert my_runner.get_cache_key() != their_runner.get_cache_key()

    def test_creator_exemption_partitions_cache_between_identically_denied_users(self):
        # The same notebook is denied to both users, so their deny sets match - but the guard keeps it
        # visible to whoever created it, so they must not share a cache entry.
        from products.notebooks.backend.models import Notebook

        other_user = self._create_user("other@posthog.com")
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, title="Mine")
        self._ac(resource="notebook", access_level="editor")
        self._ac(resource="notebook", resource_id=str(notebook.id), access_level="none")

        query = {"kind": "HogQLQuery", "query": "select * from system.notebooks"}
        creator_runner = HogQLQueryRunner(query=query, team=self.team, user=self.user)
        other_runner = HogQLQueryRunner(query=query, team=self.team, user=other_user)

        assert creator_runner.get_cache_payload()["restricted_objects"] == {"notebook": [str(notebook.id)]}
        assert other_runner.get_cache_payload()["restricted_objects"] == {"notebook": [str(notebook.id)]}
        assert creator_runner.get_cache_key() != other_runner.get_cache_key()

    def test_creator_exemption_partitions_cache_without_object_level_rules(self):
        # A resource deny still leaves a creator's own objects visible. With no object rules, both users
        # otherwise have the same fingerprint and could be served each other's cached result.
        from products.notebooks.backend.models import Notebook

        other_user = self._create_user("other@posthog.com")
        Notebook.objects.create(team=self.team, created_by=self.user, title="Mine")
        self._ac(resource="notebook", access_level="none")

        query = {"kind": "HogQLQuery", "query": "select * from system.notebooks"}
        creator_runner = HogQLQueryRunner(query=query, team=self.team, user=self.user)
        other_runner = HogQLQueryRunner(query=query, team=self.team, user=other_user)

        assert "restricted_objects" not in creator_runner.get_cache_payload()
        assert "restricted_objects" not in other_runner.get_cache_payload()
        assert creator_runner.get_cache_payload()["restricted_resources"] == ["notebook"]
        assert other_runner.get_cache_payload()["restricted_resources"] == ["notebook"]
        assert creator_runner.get_cache_key() != other_runner.get_cache_key()

    def test_run_recomputes_fingerprint_when_user_changes(self):
        # run(user=...) swaps the user after construction; the snapshot must rebuild for the new user.
        other_user = self._create_user("other@posthog.com")
        other_membership = other_user.organization_memberships.get(organization=self.organization)
        self._ac(resource="notebook", access_level="none")
        # Personal grant for other_user only - the two users must land in different cache partitions.
        self._ac(resource="notebook", access_level="editor", organization_member=other_membership)

        runner = self._runner(self.user, AnalyticsQueryRunner)
        key_restricted = runner.get_cache_key()

        runner.user = other_user
        runner._on_user_changed()
        key_granted = runner.get_cache_key()

        assert key_restricted != key_granted

    def test_fingerprint_and_schema_filter_share_one_instance(self):
        # The ctx runner's fingerprint reuses the instance create_for preloaded on the database, so
        # the cache key and schema filtering resolve from the same rows (no drift).
        runner = self._runner(self.user)
        assert runner.database.user_access_control is runner.user_access_control

    def test_cache_payload_preloads_access_controls_once(self):
        # The memoized snapshot means both fingerprint helpers + repeated calls share one preload.
        self._ac(resource="notebook", access_level="none")
        runner = self._runner(self.user, AnalyticsQueryRunner)

        with CaptureQueriesContext(connection) as ctx:
            runner.get_cache_key()
            runner.get_cache_key()

        ac_queries = [q["sql"] for q in ctx.captured_queries if "ee_accesscontrol" in q["sql"]]
        assert len(ac_queries) == 1, ac_queries

    def test_run_issues_bounded_access_control_queries(self):
        """End-to-end: building the database (schema filtering) plus computing the cache key issues
        exactly two access-control queries - one for property-level AC and one shared bulk fetch for
        resource/object AC - regardless of how many resources/objects/system tables exist. Schema
        filtering must reuse the fingerprint's UserAccessControl, not issue its own ee_accesscontrol
        query."""
        from products.access_control.backend.property_access_control import restriction_cache_scope

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL},
        ]
        self.organization.save()
        self._ac(resource="notebook", access_level="none")

        with (
            restriction_cache_scope(),
            CaptureQueriesContext(connection) as ctx,
        ):
            runner = self._runner(self.user)
            runner.get_cache_key()

        # Guard against a false pass: prove schema filtering actually ran and consulted access control
        # (it removed the notebook-scoped system table for this denied user). Without this, a single
        # ee_accesscontrol query could come from the fingerprint alone and the "shared fetch" claim
        # would be untested.
        assert "system.notebooks" in runner.database._denied_tables

        sqls = [q["sql"] for q in ctx.captured_queries]
        resource_object_ac = [s for s in sqls if "ee_accesscontrol" in s]
        property_ac = [s for s in sqls if "access_control_propertyaccesscontrol" in s]

        # One shared bulk fetch for resource/object AC (schema filtering + fingerprint), one for property AC.
        assert len(resource_object_ac) == 1, resource_object_ac
        assert len(property_ac) == 1, property_ac

    def test_create_for_reuses_preloaded_user_access_control(self):
        # HogQLQueryRunner (a base AnalyticsQueryRunner) builds its database lazily inside
        # execute_hogql_query, so it can't share via self.database like the ctx runner does. Instead
        # it hands its warm fingerprint snapshot to create_for, which must reuse it rather than issue
        # a second ee_accesscontrol fetch. This is the base-runner equivalent of the ctx-runner budget
        # asserted in test_run_issues_bounded_access_control_queries.
        self._ac(resource="notebook", access_level="none")
        user_access_control = UserAccessControl(user=self.user, team=self.team)
        # Warm the snapshot - the single bulk fetch the fingerprint already paid for.
        _ = user_access_control.blocked_resources

        with CaptureQueriesContext(connection) as ctx:
            database = Database.create_for(team=self.team, user=self.user, user_access_control=user_access_control)

        # Same object reused, table still denied, and no second ee_accesscontrol fetch.
        assert database.user_access_control is user_access_control
        assert "system.notebooks" in database._denied_tables
        ac_queries = [q["sql"] for q in ctx.captured_queries if "ee_accesscontrol" in q["sql"]]
        assert ac_queries == [], ac_queries

    def test_unentitled_org_skips_access_control_fingerprint(self):
        # Without the ACCESS_CONTROL entitlement no user can be restricted, so computing the cache key
        # must not issue the access-control read
        self.organization.available_product_features = []
        self.organization.save()

        runner = self._runner(self.user, base=AnalyticsQueryRunner, queried_resources=set())
        with CaptureQueriesContext(connection) as ctx:
            runner.get_cache_key()

        ac_queries = [q["sql"] for q in ctx.captured_queries if "ee_accesscontrol" in q["sql"]]
        assert ac_queries == [], ac_queries

        # Entitlement is read off the team's org, so the gate must short-circuit without building
        # user_access_control (whose membership/preload reads are what we're avoiding per query).
        assert runner._user_access_control is None


def _per_query_memory_error() -> ClickHouseQueryMemoryLimitExceeded:
    server_error = ServerException("Memory limit (for query) exceeded: would use 30.1 GiB", code=241)
    error = wrap_clickhouse_query_error(server_error)
    error.__cause__ = server_error  # as the ClickHouse client raises it
    assert isinstance(error, ClickHouseQueryMemoryLimitExceeded)
    return error


class TestQueryFailureCaching(BaseTest):
    def tearDown(self):
        super().tearDown()
        cache.clear()

    def _open_breaker(self, runner_class, runner, error: Optional[Exception] = None) -> mock.MagicMock:
        error = error or ClickHouseQueryTimeOut()
        kind = classify_failure(error)
        assert kind is not None
        threshold = KIND_POLICIES[kind].open_threshold
        patcher = mock.patch.object(runner_class, "_calculate", autospec=True, side_effect=error)
        mock_calculate = patcher.start()
        self.addCleanup(patcher.stop)
        for _ in range(threshold):
            with self.assertRaises(type(error)):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        assert mock_calculate.call_count == threshold
        return mock_calculate

    def test_open_breaker_serves_remembered_error_without_calculating(self):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        mock_calculate = self._open_breaker(runner_class, runner)

        with mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report:
            with self.assertRaises(ClickHouseQueryTimeOut) as ctx:
                runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
        assert mock_calculate.call_count == KIND_POLICIES["timeout"].open_threshold
        assert getattr(ctx.exception, "served_from_query_failure_cache", False)
        assert ctx.exception.status_code == 504
        assert [call.args[0] for call in report.call_args_list] == ["query execution failed"]
        refused_props = report.call_args.args[1]
        assert (refused_props["outcome"], refused_props["error_category"], refused_props["failed_in"]) == (
            "refused",
            "query_performance_error",
            "prepare",
        )

    def test_open_breaker_raises_even_with_stale_cache(self):
        # Stale data is deliberately not served to mask a failing query.
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        with time_machine.travel("2026-01-01T00:00:00Z", tick=False) as frozen:
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)  # seed the cache
            frozen.shift(timedelta(minutes=15))  # past the harness's 10-minute staleness window

            mock_calculate = self._open_breaker(runner_class, runner)
            with self.assertRaises(ClickHouseQueryTimeOut) as ctx:
                runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
            assert mock_calculate.call_count == KIND_POLICIES["timeout"].open_threshold
            assert getattr(ctx.exception, "served_from_query_failure_cache", False)

    @parameterized.expand(
        [
            ("memory_limit", _per_query_memory_error),
            ("query_size", ClickHouseQuerySizeExceeded),
        ]
    )
    def test_deterministic_kinds_open_on_first_failure(self, _name, make_error):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        error = make_error()
        mock_calculate = self._open_breaker(runner_class, runner, error=error)
        assert mock_calculate.call_count == 1

        with self.assertRaises(type(error)) as ctx:
            runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE)
        assert mock_calculate.call_count == 1
        assert getattr(ctx.exception, "served_from_query_failure_cache", False)

    @parameterized.expand(
        [
            ("the flag still shows", _QUERY_SCAN_FLAG_SHOW, True, True),
            ("the flag moved to log_only", _QUERY_SCAN_FLAG_LOG_ONLY, True, False),
            ("the flag is off", None, True, False),
            ("a shared link viewer replays it", _QUERY_SCAN_FLAG_SHOW, False, False),
        ]
    )
    def test_a_replayed_failure_carries_the_scan_pointer_under_the_flag_as_it_is_now(
        self, _name, flag_at_replay, real_user, expect_pointer
    ):
        # The pointer was stored under the flag of the first failure. The error body renders it as
        # scan UI, so a flag since turned off must hide it the way it hides a fresh summary.
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)

        def calculate_until_clickhouse_gives_up(_self: QueryRunner) -> None:
            record(rows_read=90, duration_ms=4000.0)
            raise _per_query_memory_error()

        redis_client = mock.Mock()
        redis_client.get.return_value = json.dumps({"pending": True})
        with (
            mock.patch("posthog.query_scan.slot.query_cache_raw_client", return_value=redis_client),
            mock.patch("posthog.query_scan.trigger._KINDS_A_PERSON_BUILDS", _KINDS_WITH_THE_TEST_KIND),
            mock.patch.object(
                runner_class, "_calculate", autospec=True, side_effect=calculate_until_clickhouse_gives_up
            ),
        ):
            with (
                mock.patch(
                    "posthog.hogql_queries.query_runner.get_query_scan_flag", return_value=_QUERY_SCAN_FLAG_SHOW
                ),
                self.assertRaises(ClickHouseQueryMemoryLimitExceeded),
            ):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, user=self.user)
            with (
                mock.patch("posthog.hogql_queries.query_runner.get_query_scan_flag", return_value=flag_at_replay),
                self.assertRaises(ClickHouseQueryMemoryLimitExceeded) as replayed,
            ):
                runner.run(
                    execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
                    user=self.user if real_user else _shared_link_user(self.team),
                )

        assert getattr(replayed.exception, "served_from_query_failure_cache", False)
        assert (getattr(replayed.exception, "query_scan", None) is not None) is expect_pointer

    def test_forced_blocking_run_respects_open_breaker(self):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        mock_calculate = self._open_breaker(runner_class, runner)

        with self.assertRaises(ClickHouseQueryTimeOut) as ctx:
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        assert mock_calculate.call_count == KIND_POLICIES["timeout"].open_threshold
        assert getattr(ctx.exception, "served_from_query_failure_cache", False)

    def test_forced_async_dispatch_respects_open_breaker(self):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        self._open_breaker(runner_class, runner, error=_per_query_memory_error())

        with mock.patch.object(runner_class, "enqueue_async_calculation", autospec=True) as mock_enqueue:
            with self.assertRaises(ClickHouseQueryMemoryLimitExceeded) as ctx:
                runner.run(execution_mode=ExecutionMode.CALCULATE_ASYNC_ALWAYS)
        mock_enqueue.assert_not_called()
        assert getattr(ctx.exception, "served_from_query_failure_cache", False)

    def test_successful_run_after_backoff_closes_the_breaker(self):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        with time_machine.travel("2026-01-01T00:00:00Z", tick=False) as frozen:
            with mock.patch.object(
                runner_class, "_calculate", autospec=True, side_effect=ClickHouseQueryTimeOut()
            ) as mock_calculate:
                for _ in range(KIND_POLICIES["timeout"].open_threshold):
                    with self.assertRaises(ClickHouseQueryTimeOut):
                        runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            assert QueryFailureCache(runner.get_cache_key()).get_open() is not None

            # while open, even a forced refresh is refused without touching ClickHouse
            with self.assertRaises(ClickHouseQueryTimeOut):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            assert mock_calculate.call_count == KIND_POLICIES["timeout"].open_threshold

            # once the backoff elapses, the next run executes (the real harness _calculate),
            # succeeds, and closes the breaker
            frozen.shift(BASE_BACKOFF + timedelta(seconds=1))
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            assert QueryFailureCache(runner.get_cache_key()).get_open() is None

    @parameterized.expand([(None,), (EventSource.CACHE_WARMING,)])
    def test_extended_budget_run_ignores_interactive_breaker(self, source: EventSource | None) -> None:
        # The async worker executes with CALCULATE_BLOCKING_ALWAYS under a 10x execution budget,
        # so a breaker opened by interactive timeouts must not stop it.
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team, limit_context=LimitContext.QUERY_ASYNC)
        failure_cache = QueryFailureCache(runner.get_cache_key())
        for _ in range(KIND_POLICIES["timeout"].open_threshold):
            failure_cache.record_failure("timeout", "timed out", budget=BUDGET_INTERACTIVE)
        assert failure_cache.get_open() is not None

        response = runner.run(
            execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
            analytics_props={"source": source} if source is not None else None,
        )
        assert response.is_cached is False
        assert failure_cache.get_open() is None  # the success closed the breaker

    def _warm(
        self,
        runner: QueryRunner,
        execution_mode: ExecutionMode = ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
    ) -> TheTestCachedBasicQueryResponse:
        return cast(
            TheTestCachedBasicQueryResponse,
            runner.run(execution_mode=execution_mode, analytics_props={"source": EventSource.CACHE_WARMING}),
        )

    @parameterized.expand([("fresh_cache", True), ("cache_miss", False)])
    def test_warming_backoff_preserves_cached_results_and_foreground_recovery(
        self, _name: str, has_fresh_cache: bool
    ) -> None:
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team, limit_context=LimitContext.QUERY_ASYNC)
        failure_cache = WarmingQueryFailureCache(runner.get_cache_key())
        with time_machine.travel("2026-01-01T00:00:00Z", tick=False) as frozen:
            if has_fresh_cache:
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            for _ in range(3):
                failure_cache.record_failure("timeout", "timed out", budget=BUDGET_EXTENDED)
            frozen.shift(BASE_BACKOFF if has_fresh_cache else timedelta(hours=1))
            assert failure_cache.get_open() is not None
            with mock.patch.object(runner_class, "_calculate", autospec=True) as calculate:
                if has_fresh_cache:
                    assert self._warm(runner).is_cached is True
                else:
                    with self.assertRaises(ClickHouseQueryTimeOut) as ctx:
                        self._warm(runner)
                    assert getattr(ctx.exception, "served_from_query_failure_cache", False)
            calculate.assert_not_called()
            response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            assert response.is_cached is False
            assert failure_cache.get_open() is None
            assert self._warm(runner).is_cached is True

    @parameterized.expand(
        [
            ("ordinary_cooldown", None, (1, 2, 3, 4, 5, 6, 7, 8, 8, 9, 9, 9, 10)),
            ("warming_cooldown", EventSource.CACHE_WARMING, (1, 2, 3, 3, 3, 4, 4, 4, 4, 4, 5, 5, 5)),
        ]
    )
    def test_hourly_ten_minute_timeouts_without_user_views_back_off_and_recover(
        self, _name: str, source: EventSource | None, executions_by_hour: tuple[int, ...]
    ) -> None:
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team, limit_context=LimitContext.QUERY_ASYNC)
        start = datetime(2026, 1, 1, tzinfo=UTC)
        with time_machine.travel(start, tick=False) as frozen:

            def time_out_after_ten_minutes(_runner: QueryRunner) -> None:
                frozen.shift(timedelta(minutes=10))
                raise ClickHouseQueryTimeOut()

            with mock.patch.object(
                runner_class, "_calculate", autospec=True, side_effect=time_out_after_ten_minutes
            ) as calculate:
                for hour, expected_executions in enumerate(executions_by_hour):
                    with self.subTest(hour=hour, expected_executions=expected_executions):
                        frozen.move_to(start + timedelta(hours=hour))
                        previous_executions = calculate.call_count
                        with self.assertRaises(ClickHouseQueryTimeOut) as ctx:
                            runner.run(
                                execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
                                analytics_props={"source": source} if source is not None else None,
                            )
                        assert calculate.call_count == expected_executions
                        assert bool(getattr(ctx.exception, "served_from_query_failure_cache", False)) is (
                            expected_executions == previous_executions
                        )
            frozen.move_to(start + timedelta(hours=17))
            assert self._warm(runner).is_cached is False
            assert WarmingQueryFailureCache(runner.get_cache_key()).get_open() is None
            with (
                mock.patch.object(runner_class, "_calculate", autospec=True, side_effect=ClickHouseQueryTimeOut()),
                self.assertRaises(ClickHouseQueryTimeOut),
            ):
                self._warm(runner, ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            assert WarmingQueryFailureCache(runner.get_cache_key()).get_open() is None

    def test_extended_budget_run_blocked_by_extended_breaker(self):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team, limit_context=LimitContext.QUERY_ASYNC)
        failure_cache = QueryFailureCache(runner.get_cache_key())
        for _ in range(KIND_POLICIES["timeout"].open_threshold):
            failure_cache.record_failure("timeout", "timed out", budget=BUDGET_EXTENDED)
        assert failure_cache.get_open() is not None

        with self.assertRaises(ClickHouseQueryTimeOut) as ctx:
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        assert getattr(ctx.exception, "served_from_query_failure_cache", False)

    def test_interactive_timeout_breaker_spares_extended_budget(self):
        # Interactive attempts run with a 10x smaller execution budget than the async worker, so
        # a breaker opened by sync timeouts must still let async recalculation be enqueued.
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        self._open_breaker(runner_class, runner)

        with mock.patch.object(
            runner_class, "enqueue_async_calculation", autospec=True, return_value=None
        ) as mock_enqueue:
            response = runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE)
        mock_enqueue.assert_called_once()
        assert isinstance(response, CacheMissResponse)

    def test_memory_limit_breaker_forbids_extended_budget(self):
        # Memory-limit failures don't depend on the execution-time budget, so the breaker covers
        # the async path too.
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        self._open_breaker(runner_class, runner, error=_per_query_memory_error())

        with mock.patch.object(runner_class, "enqueue_async_calculation", autospec=True) as mock_enqueue:
            with self.assertRaises(ClickHouseQueryMemoryLimitExceeded) as ctx:
                runner.run(execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE)
        mock_enqueue.assert_not_called()
        assert getattr(ctx.exception, "served_from_query_failure_cache", False)


def _single_flight_flag(key: str, *args: Any, **kwargs: Any) -> bool:
    return key == QUERY_SINGLE_FLIGHT_FLAG


class _LeaderInterrupted(BaseException):
    pass


class TestQuerySingleFlightRunner(BaseTest):
    def tearDown(self):
        super().tearDown()
        cache.clear()

    def _become_follower(self, wait_result: Any = None) -> None:
        if wait_result is None:
            wait_result = FlightWait(outcome="released")
        wait_kwargs = {"side_effect": wait_result} if callable(wait_result) else {"return_value": wait_result}
        for name, kwargs in (("acquire", {"return_value": False}), ("wait", wait_kwargs)):
            patcher = mock.patch.object(QuerySingleFlight, name, autospec=True, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _flight_of(runner: Any) -> QuerySingleFlight:
        return QuerySingleFlight(
            runner.get_cache_key(), budget_for_limit_context(runner.limit_context), runner.single_flight_variant()
        )

    @parameterized.expand([("tagged", None), ("passed_to_the_runner", ClickHouseUser.ALERTS_PLATFORM_INSIGHT)])
    def test_runs_as_another_clickhouse_user_do_not_share_a_flight(self, _name, runner_user):
        runner_class = setup_test_query_runner_class()
        default = self._flight_of(runner_class(query={"some_attr": "bla"}, team=self.team))
        other = runner_class(query={"some_attr": "bla"}, team=self.team, ch_user=runner_user or ClickHouseUser.DEFAULT)
        with tags_context(ch_user=None if runner_user else ClickHouseUser.ALERTS_PLATFORM_INSIGHT):
            flight = self._flight_of(other)

        assert flight.lock_key != default.lock_key

    @parameterized.expand([("success", None), ("failure", ClickHouseQueryTimeOut), ("interrupted", _LeaderInterrupted)])
    def test_leader_releases_the_flight(self, _name, error_class):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
            if error_class is None:
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            else:
                with mock.patch.object(runner_class, "_calculate", autospec=True, side_effect=error_class()):
                    with self.assertRaises(error_class):
                        runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

        probe = self._flight_of(runner)
        self.addCleanup(probe.release)
        assert probe.acquire() is True  # the leader released its lock

    def test_leader_records_its_failure_before_releasing_the_flight(self):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        recorded_at_release: list[bool] = []
        published: list[Any] = []

        def note_failure(flight: QuerySingleFlight, failure: Any) -> None:
            recorded_at_release.append(QueryFailureCache(runner.get_cache_key()).get_open() is not None)
            published.append(failure)

        with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
            with mock.patch.object(runner_class, "_calculate", autospec=True, side_effect=_per_query_memory_error()):
                with mock.patch.object(QuerySingleFlight, "fail", autospec=True, side_effect=note_failure):
                    with self.assertRaises(ClickHouseQueryMemoryLimitExceeded):
                        runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        assert recorded_at_release == [True]
        assert published == [SharedFailure(message="Memory limit (for query) exceeded: would use 30.1 GiB", code=241)]

    def test_leader_that_stores_nothing_publishes_nothing(self):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
            with mock.patch.object(QueryCache, "store_result", autospec=True, return_value=False):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        assert self._flight_of(runner).wait(timeout_seconds=0) == FlightWait(outcome="released")

    @parameterized.expand(
        [
            (
                "clickhouse_error",
                SharedFailure(message="Memory limit (for query) exceeded", code=241),
                ClickHouseQueryMemoryLimitExceeded,
            ),
            (
                "hogql_error",
                SharedFailure(message="Unknown field: nope", class_name="QueryError", start=7, end=11),
                QueryError,
            ),
        ]
    )
    def test_follower_fails_the_way_the_leader_published(self, _name, failure, error_class):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        self._become_follower(FlightWait(outcome="failed", failure=failure))
        with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
            with mock.patch.object(runner_class, "_calculate", autospec=True) as mock_calculate:
                with self.assertRaises(error_class) as ctx:
                    runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        mock_calculate.assert_not_called()
        assert getattr(ctx.exception, "served_from_query_single_flight", False)

    def test_follower_denied_the_leaders_trace_rows_gets_the_access_error(self):
        query = HogQLQuery(query="select name from posthog.trace_spans")
        with (
            mock.patch("posthog.hogql.query.sync_execute", return_value=([], [("name", "String")])),
            # Stands in for an indirect read the name-based fingerprint misses, so both principals share one flight.
            mock.patch("posthog.hogql_queries.query_runner.queried_access_controlled_resources", return_value=set()),
        ):
            get_query_runner(query, self.team, user=self.user).run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            self._become_follower(FlightWait(outcome="done", last_refresh=datetime(2026, 1, 1, tzinfo=UTC)))
            with (
                mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag),
                credential_denied_scopes(["tracing"]),
                self.assertRaises(TableAccessDeniedError),
            ):
                get_query_runner(query, self.team, user=self.user).run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

    def test_follower_denied_a_system_table_the_leader_read_gets_the_access_error(self):
        query = HogQLQuery(query="select short_id from system.notebooks")
        with (
            mock.patch("posthog.hogql.query.sync_execute", return_value=([], [("short_id", "String")])),
            mock.patch("posthog.hogql_queries.query_runner.queried_access_controlled_resources", return_value=set()),
        ):
            get_query_runner(query, self.team, user=self.user).run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
            # The follower is denied a resource only `system.*` tables carry, so the error must still name a table.
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
            AccessControl.objects.create(team=self.team, resource="notebook", access_level="none")
            self._become_follower(FlightWait(outcome="done", last_refresh=datetime(2026, 1, 1, tzinfo=UTC)))
            with (
                mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag),
                self.assertRaisesMessage(TableAccessDeniedError, "system.notebooks"),
            ):
                get_query_runner(query, self.team, user=self.user).run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)

    @parameterized.expand(
        [
            ("leader_failed_without_a_shareable_failure", FlightWait(outcome="failed")),
            (
                "published_failure_unknown_to_this_version",
                FlightWait(outcome="failed", failure=SharedFailure(message="x", class_name="RenamedInANewerDeploy")),
            ),
            ("leader_vanished", FlightWait(outcome="released")),
            ("published_entry_never_landed", FlightWait(outcome="done", last_refresh=datetime(2026, 1, 1, tzinfo=UTC))),
        ]
    )
    def test_follower_fails_instead_of_running_when_the_leader_leaves_nothing_to_serve(self, _name, wait_result):
        runner_class = setup_test_query_runner_class()
        runner_class(query={"some_attr": "bla"}, team=self.team).run(
            execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS
        )  # fresh for this request, but not written by the leader

        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        self._become_follower(wait_result)
        with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
            with mock.patch.object(runner_class, "_calculate", autospec=True) as mock_calculate:
                with self.assertRaises(QueryRanConcurrently):
                    runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        mock_calculate.assert_not_called()

    @parameterized.expand(
        [
            ("flight_unavailable", FlightWait(outcome="unavailable")),
            ("leader_held_the_lock_past_the_follower_wait", FlightWait(outcome="timeout")),
        ]
    )
    def test_follower_runs_alone_when_the_leader_cannot_serve_it(self, _name, wait_result):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        self._become_follower(wait_result)
        with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
            response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        assert response.is_cached is False

    @parameterized.expand([("flight_unavailable", "unavailable"), ("leader_held_the_lock_past_the_wait", "timeout")])
    def test_follower_that_would_run_alone_respects_a_breaker_opened_while_it_waited(self, _name, outcome):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        failure_cache = QueryFailureCache(runner.get_cache_key())

        def breaker_opens_during_the_wait(*args: Any, **kwargs: Any) -> FlightWait:
            for _ in range(KIND_POLICIES["timeout"].open_threshold):
                failure_cache.record_failure("timeout", "timed out", budget=BUDGET_INTERACTIVE)
            return FlightWait(outcome=outcome)

        self._become_follower(breaker_opens_during_the_wait)
        with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
            with mock.patch.object(runner_class, "_calculate", autospec=True) as mock_calculate:
                with self.assertRaises(ClickHouseQueryTimeOut):
                    runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        mock_calculate.assert_not_called()

    def test_leader_tells_followers_once_its_calculation_starts_a_clickhouse_query(self):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        querying_key = self._flight_of(runner).querying_key
        calculate = runner_class._calculate
        marked_while_calculating: list[bool] = []

        def calculate_with_a_clickhouse_query(runner_self: Any) -> Any:
            notify_query_started()
            marked_while_calculating.append(bool(qc_storage.query_cache_raw_client().exists(querying_key)))
            return calculate(runner_self)

        with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
            with mock.patch.object(
                runner_class, "_calculate", autospec=True, side_effect=calculate_with_a_clickhouse_query
            ):
                runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        assert marked_while_calculating == [True]
        assert not qc_storage.query_cache_raw_client().exists(querying_key)

    @parameterized.expand(
        [
            ("budget", {"limit_context": LimitContext.QUERY_ASYNC}),
            ("workload", {"workload": Workload.OFFLINE}),
        ]
    )
    def test_runs_that_differ_in_limits_do_not_share_a_flight(self, _name, other_kwargs):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)
        other = runner_class(query={"some_attr": "bla"}, team=self.team, **other_kwargs)
        assert other.get_cache_key() == runner.get_cache_key()  # the cache key cannot tell them apart
        other_leader = self._flight_of(other)
        self.addCleanup(other_leader.release)
        assert other_leader.acquire() is True
        with mock.patch.object(QuerySingleFlight, "wait", autospec=True) as mock_wait:
            with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
                response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        mock_wait.assert_not_called()
        assert response.is_cached is False  # it led a flight of its own

    def test_follower_serves_the_entry_the_leader_wrote(self):
        runner_class = setup_test_query_runner_class()
        with time_machine.travel("2026-01-01T00:00:00Z", tick=False) as frozen:
            runner_class(query={"some_attr": "bla"}, team=self.team).run(
                execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS
            )  # an earlier entry, still fresh for this request

            def leader_writes_while_we_wait(*args: Any, **kwargs: Any) -> FlightWait:
                frozen.shift(timedelta(seconds=1))
                with mock.patch("posthoganalytics.feature_enabled", return_value=False):
                    leader_response = runner_class(query={"some_attr": "bla"}, team=self.team).run(
                        execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS
                    )
                return FlightWait(outcome="done", last_refresh=leader_response.last_refresh)

            runner = runner_class(query={"some_attr": "bla"}, team=self.team)
            self._become_follower(leader_writes_while_we_wait)
            with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
                with mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report:
                    response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        assert response.is_cached is True
        assert response.last_refresh == datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC)  # the leader's, not the earlier entry
        assert report.call_args.args[0] == "query executed"
        assert report.call_args.args[1]["cache_hit"] is True
        assert report.call_args.args[1]["execution_path"] == "single_flight_follower"

    def test_follower_serves_the_published_entry_whatever_cache_age_was_requested(self):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team)

        def leader_writes_while_we_wait(*args: Any, **kwargs: Any) -> FlightWait:
            with mock.patch("posthoganalytics.feature_enabled", return_value=False):
                leader_response = runner_class(query={"some_attr": "bla"}, team=self.team).run(
                    execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS
                )
            return FlightWait(outcome="done", last_refresh=leader_response.last_refresh)

        self._become_follower(leader_writes_while_we_wait)
        with mock.patch("posthoganalytics.feature_enabled", side_effect=_single_flight_flag):
            response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, cache_age_seconds=0)
        assert response.is_cached is True  # a zero cache age window must not reject the leader's own write

    @parameterized.expand(
        [
            ("flag_off", False, None, False),
            ("export", True, LimitContext.EXPORT, False),
            ("skipped_by_the_caller", True, None, True),
        ]
    )
    def test_runs_that_cannot_share_a_result_never_touch_the_flight(self, _name, flag_on, limit_context, skipped):
        runner_class = setup_test_query_runner_class()
        runner = runner_class(query={"some_attr": "bla"}, team=self.team, limit_context=limit_context)
        flags = _single_flight_flag if flag_on else (lambda *args, **kwargs: False)
        with mock.patch.object(QuerySingleFlight, "acquire", autospec=True, return_value=False) as mock_acquire:
            with mock.patch("posthoganalytics.feature_enabled", side_effect=flags):
                with skip_query_single_flight() if skipped else nullcontext():
                    response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        mock_acquire.assert_not_called()
        assert response.is_cached is False


class TestRunnersBuildDatabaseOnce(ClickhouseTestMixin, APIBaseTest):
    # Guards the context threading in each runner's _calculate: the one Database build
    # must go through shared_database (visible as the build_shared_database timing),
    # so every execute_hogql_query call in the same run reuses it instead of the
    # executor building its own.
    @parameterized.expand(
        [
            ("hogql", HogQLQuery(query="select count() from events")),
            (
                "hogql_filtered",
                HogQLQuery(
                    query="select count() from events where {filters}",
                    filters=HogQLFilters(dateRange=DateRange(date_from="-7d")),
                ),
            ),
            ("events", EventsQuery(select=["event"])),
            ("sessions", SessionsQuery(select=["session_id"])),
            ("actors", ActorsQuery(select=["person"])),
            ("sessions_timeline", SessionsTimelineQuery()),
            ("groups", GroupsQuery(group_type_index=0)),
            ("property_values", PropertyValuesQuery(property_key="email", property_type=PropertyType.PERSON)),
        ]
    )
    def test_calculate_builds_database_once_via_shared_path(self, _name: str, query: BaseModel) -> None:
        runner = get_query_runner(query=query, team=self.team, user=self.user)
        with mock.patch.object(Database, "create_for", wraps=Database.create_for) as create_for:
            runner.calculate()
        assert create_for.call_count == 1
        assert any("build_shared_database" in key for key in runner.timings.to_dict())


class TestQueryRunnerRetentionTtl(BaseTest):
    def tearDown(self) -> None:
        super().tearDown()
        cache.clear()

    def test_run_applies_programmatic_retention_ttl(self) -> None:
        TestQueryRunner = setup_test_query_runner_class()
        runner = TestQueryRunner(query={"some_attr": "bla"}, team=self.team)
        redis_key = entry_redis_key(runner.get_cache_key())

        try:
            tag_queries(access_method="personal_api_key")
            runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        finally:
            reset_query_tags()

        assert 0 < qc_storage.query_cache_raw_client().ttl(redis_key) <= settings.CACHED_RESULTS_PROGRAMMATIC_TTL

        runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, insight_id=1)

        assert qc_storage.query_cache_raw_client().ttl(redis_key) > settings.CACHED_RESULTS_PROGRAMMATIC_TTL
