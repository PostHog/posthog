from datetime import UTC, datetime, timedelta
from typing import Any, Optional

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_flag_evaluations,
    _create_person,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)
from unittest import mock

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.schema import (
    ActionConversionGoal,
    CompareFilter,
    CustomEventConversionGoal,
    DateRange,
    EventPropertyFilter,
    HogQLQueryModifiers,
    PersonPropertyFilter,
    PropertyOperator,
    SessionPropertyFilter,
    SessionTableVersion,
    WebAnalyticsQueryModifiers,
    WebOverviewQuery,
    WebPageDirectoryQuery,
    WebStatsBreakdown,
    WebStatsTableQuery,
)

from posthog.hogql.database.database import Database

from posthog.clickhouse.query_tagging import Feature, reset_query_tags, tag_queries
from posthog.models.instance_setting import override_instance_config
from posthog.models.scoping import team_scope
from posthog.models.utils import uuid7

from products.actions.backend.facade.testing import create_action
from products.data_tools.backend.models.expression import DataWarehouseExpression
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig
from products.web_analytics.backend.hogql_queries.stats_table import WebStatsTableQueryRunner
from products.web_analytics.backend.hogql_queries.web_analytics_query_runner import session_restriction_pays
from products.web_analytics.backend.hogql_queries.web_dimensional_precompute import dimensional_insert_modifiers
from products.web_analytics.backend.hogql_queries.web_dimensional_read import WEB_ANALYTICS_DIMENSIONAL_TOP_K_PATHS_FLAG
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import compute_shape_key
from products.web_analytics.backend.hogql_queries.web_overview import WebOverviewQueryRunner
from products.web_analytics.backend.hogql_queries.web_page_directory import WebPageDirectoryQueryRunner
from products.web_analytics.backend.warming.read_history import shape_read_hours

_DIMENSIONAL_RANGE = DateRange(date_from="2023-12-08", date_to="2023-12-15")


@snapshot_clickhouse_queries
class TestWebStatsTableQueryRunner(ClickhouseTestMixin, APIBaseTest):
    def _create_events(self, data, event="$pageview"):
        for id, timestamps in data:
            with time_machine.travel(timestamps[0][0], tick=False):
                _create_person(
                    team_id=self.team.pk,
                    distinct_ids=[id],
                    properties={
                        "name": id,
                        **({"email": "test@posthog.com"} if id == "test" else {}),
                    },
                )
            for timestamp, *rest in timestamps:
                properties = rest[0] if rest else {}
                _create_event(
                    team=self.team,
                    event=event,
                    distinct_id=id,
                    timestamp=timestamp,
                    properties={
                        **properties,
                    },
                )

    def _create_web_stats_table_query(self, date_from, date_to, properties, breakdown_by=WebStatsBreakdown.PAGE):
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from=date_from, date_to=date_to), properties=properties, breakdownBy=breakdown_by
        )
        return WebStatsTableQueryRunner(team=self.team, query=query)

    def _create__web_overview_query(self, date_from, date_to, properties):
        query = WebOverviewQuery(
            dateRange=DateRange(date_from=date_from, date_to=date_to),
            properties=properties,
        )
        return WebOverviewQueryRunner(team=self.team, query=query)

    @parameterized.expand(
        [
            # PAGE without bounce/avg-time displays no session-derived column,
            # so it takes the no-join simple-breakdown fast path.
            (
                "simple_breakdown",
                WebStatsBreakdown.PAGE,
                False,
                False,
                None,
                "stats_table_no_join_simple_breakdown_query",
            ),
            (
                "channel_type",
                WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
                False,
                False,
                None,
                "stats_table_channel_type_query",
            ),
            ("path_bounce", WebStatsBreakdown.PAGE, True, False, None, "stats_table_path_bounce_query"),
            (
                "path_bounce_and_avg_time",
                WebStatsBreakdown.PAGE,
                False,
                True,
                None,
                "stats_table_path_bounce_and_avg_time_query",
            ),
            (
                "entry_bounce",
                WebStatsBreakdown.INITIAL_PAGE,
                True,
                False,
                None,
                "stats_table_entry_bounce_query",
            ),
            (
                "frustration_metrics",
                WebStatsBreakdown.FRUSTRATION_METRICS,
                False,
                False,
                None,
                "stats_table_frustration_metrics_query",
            ),
            (
                "preaggregated",
                WebStatsBreakdown.PAGE,
                False,
                False,
                HogQLQueryModifiers(useWebAnalyticsPreAggregatedTables=True),
                "stats_table_no_join_simple_breakdown_query",
            ),
            (
                "preaggregated_entry_bounce",
                WebStatsBreakdown.INITIAL_PAGE,
                True,
                False,
                HogQLQueryModifiers(useWebAnalyticsPreAggregatedTables=True),
                "stats_table_entry_bounce_query",
            ),
            (
                "preaggregated_generic",
                WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
                False,
                False,
                HogQLQueryModifiers(useWebAnalyticsPreAggregatedTables=True),
                "stats_table_channel_type_query",
            ),
        ]
    )
    def test_stats_table_query_type_tracks_strategy(
        self,
        _name: str,
        breakdown_by: WebStatsBreakdown,
        include_bounce_rate: bool,
        include_avg_time_on_page: bool,
        modifiers: HogQLQueryModifiers | None,
        expected_query_type: str,
    ) -> None:
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2023-12-08", date_to="2023-12-15"),
            properties=[],
            breakdownBy=breakdown_by,
            includeBounceRate=include_bounce_rate,
            includeAvgTimeOnPage=include_avg_time_on_page,
        )
        runner = WebStatsTableQueryRunner(team=self.team, query=query, modifiers=modifiers)

        self.assertEqual(runner.clickhouse_query_type(), expected_query_type)

    def test_team_with_legacy_pre_aggregated_setting_is_not_served_from_legacy_tables(self) -> None:
        self.team.modifiers = {"useWebAnalyticsPreAggregatedTables": True}
        self.team.save()
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2023-12-08", date_to="2023-12-15"),
            properties=[],
            breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
        )
        runner = WebStatsTableQueryRunner(team=self.team, query=query)

        self.assertEqual(runner.clickhouse_query_type(), "stats_table_channel_type_query")

    def test_bypass_run_does_not_share_cache_or_single_flight_with_user_run(self) -> None:
        query = WebOverviewQuery(dateRange=DateRange(date_from="2023-12-08", date_to="2023-12-15"), properties=[])

        user_run = WebOverviewQueryRunner(team=self.team, query=query)
        bypass_run = WebOverviewQueryRunner(team=self.team, query=query, bypass_warehouse_access_control=True)

        assert user_run.get_cache_key() != bypass_run.get_cache_key()
        assert user_run.single_flight_variant() != bypass_run.single_flight_variant()

    @parameterized.expand(
        [
            ("overview", WebOverviewQueryRunner, WebOverviewQuery(dateRange=_DIMENSIONAL_RANGE, properties=[])),
            (
                "stats_table",
                WebStatsTableQueryRunner,
                WebStatsTableQuery(dateRange=_DIMENSIONAL_RANGE, properties=[], breakdownBy=WebStatsBreakdown.PAGE),
            ),
            (
                "page_directory",
                WebPageDirectoryQueryRunner,
                WebPageDirectoryQuery(
                    dateRange=_DIMENSIONAL_RANGE,
                    properties=[],
                    webQueryModifiers=WebAnalyticsQueryModifiers(useDimensionalTables=True),
                ),
            ),
        ]
    )
    def test_dimensional_read_kill_switch_changes_the_cache_key(self, _name, runner_class, query) -> None:
        def cache_key(reads_disabled: bool) -> str:
            with (
                mock.patch(
                    "products.web_analytics.backend.hogql_queries.web_dimensional_read.dimensional_team_ids",
                    return_value=[self.team.pk],
                ),
                mock.patch(
                    "products.web_analytics.backend.hogql_queries.web_dimensional_read.feature_enabled_or_false",
                    return_value=reads_disabled,
                ),
            ):
                return runner_class(team=self.team, query=query).get_cache_key()

        assert cache_key(reads_disabled=False) != cache_key(reads_disabled=True)

    def test_top_k_paths_flag_changes_the_stats_table_cache_key(self) -> None:
        query = WebStatsTableQuery(dateRange=_DIMENSIONAL_RANGE, properties=[], breakdownBy=WebStatsBreakdown.PAGE)

        def cache_key(top_k_paths: bool) -> str:
            with (
                mock.patch(
                    "products.web_analytics.backend.hogql_queries.web_dimensional_read.dimensional_team_ids",
                    return_value=[self.team.pk],
                ),
                mock.patch(
                    "products.web_analytics.backend.hogql_queries.web_dimensional_read.feature_enabled_or_false",
                    side_effect=lambda key, *args, **kwargs: (
                        top_k_paths and key == WEB_ANALYTICS_DIMENSIONAL_TOP_K_PATHS_FLAG
                    ),
                ),
            ):
                return WebStatsTableQueryRunner(team=self.team, query=query).get_cache_key()

        assert cache_key(top_k_paths=False) != cache_key(top_k_paths=True)

    @parameterized.expand([("toggle_on", True, True), ("toggle_off", False, False)])
    def test_precompute_toggle_shares_cache_only_when_on(self, _name: str, toggle: bool, shares_key: bool) -> None:
        date_range = DateRange(date_from="2023-12-08", date_to="2023-12-15")
        untouched = WebOverviewQuery(dateRange=date_range, properties=[])
        toggled = WebOverviewQuery(dateRange=date_range, properties=[], useWebAnalyticsPrecompute=toggle)

        untouched_key = WebOverviewQueryRunner(team=self.team, query=untouched).get_cache_key()
        toggled_key = WebOverviewQueryRunner(team=self.team, query=toggled).get_cache_key()

        assert (untouched_key == toggled_key) is shares_key


class TestWebAnalyticsBreakdownTagging(ClickhouseTestMixin, APIBaseTest):
    @parameterized.expand(
        [
            ("page", WebStatsBreakdown.PAGE, ["Page"]),
            ("browser", WebStatsBreakdown.BROWSER, ["Browser"]),
            ("initial_channel_type", WebStatsBreakdown.INITIAL_CHANNEL_TYPE, ["InitialChannelType"]),
            ("country", WebStatsBreakdown.COUNTRY, ["Country"]),
        ]
    )
    def test_calculate_tags_breakdown_by_for_stats_table_query(
        self,
        _name: str,
        breakdown_by: WebStatsBreakdown,
        expected_breakdown_by: list[str],
    ) -> None:
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2023-12-08", date_to="2023-12-15"),
            properties=[],
            breakdownBy=breakdown_by,
        )
        runner = WebStatsTableQueryRunner(team=self.team, query=query)

        with mock.patch(
            "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.tag_queries",
            wraps=tag_queries,
        ) as spy:
            runner.calculate()

        breakdown_calls = [c for c in spy.call_args_list if "breakdown_by" in c.kwargs]
        self.assertEqual(len(breakdown_calls), 1, f"expected one breakdown_by tag, got: {spy.call_args_list}")
        self.assertEqual(breakdown_calls[0].kwargs["breakdown_by"], expected_breakdown_by)

    def test_calculate_does_not_tag_breakdown_by_when_query_has_no_breakdown(self) -> None:
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-12-08", date_to="2023-12-15"),
            properties=[],
        )
        runner = WebOverviewQueryRunner(team=self.team, query=query)

        with mock.patch(
            "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.tag_queries",
            wraps=tag_queries,
        ) as spy:
            runner.calculate()

        breakdown_calls = [c for c in spy.call_args_list if "breakdown_by" in c.kwargs]
        self.assertEqual(breakdown_calls, [], f"did not expect any breakdown_by tag, got: {spy.call_args_list}")


class TestWebAnalyticsDatabaseBuild(ClickhouseTestMixin, APIBaseTest):
    PERSON_FILTER = {"key": "email", "value": "@posthog.com", "operator": "not_icontains", "type": "person"}
    HOGQL_FILTER = {"key": "1 = 1", "type": "hogql"}

    @parameterized.expand(
        [
            ("stats_table_without_filters", "stats_table", [], [], None, False),
            ("overview_without_filters", "overview", [], [], None, False),
            (
                "stats_table_with_event_filter",
                "stats_table",
                [EventPropertyFilter(key="$browser", value="Chrome", operator=PropertyOperator.EXACT)],
                [],
                None,
                False,
            ),
            (
                "stats_table_with_person_filter",
                "stats_table",
                [PersonPropertyFilter(key="email", value="test@posthog.com", operator=PropertyOperator.EXACT)],
                [],
                None,
                False,
            ),
            ("overview_with_person_test_account_filter", "overview", [], [PERSON_FILTER], None, False),
            ("overview_with_hogql_test_account_filter", "overview", [], [HOGQL_FILTER], None, True),
            ("overview_with_custom_event_goal", "overview", [], [], "custom_event", False),
            ("stats_table_with_person_action_goal", "stats_table", [], [], PERSON_FILTER, False),
            ("stats_table_with_hogql_action_goal", "stats_table", [], [], HOGQL_FILTER, True),
            (
                "stats_table_with_built_in_session_filter",
                "stats_table",
                [SessionPropertyFilter(key="$entry_pathname", value="/", operator=PropertyOperator.EXACT)],
                [],
                None,
                False,
            ),
            (
                "stats_table_with_saved_session_expression_filter",
                "stats_table",
                [SessionPropertyFilter(key="is_long_session", value="1", operator=PropertyOperator.EXACT)],
                [],
                None,
                True,
            ),
        ]
    )
    def test_full_database_is_built_only_when_a_filter_can_read_the_warehouse(
        self, _name, kind, properties, test_account_filters, goal, builds_full_database
    ):
        with team_scope(self.team.id, canonical=True):
            DataWarehouseExpression.objects.create(
                team=self.team,
                table_name="sessions",
                field_name="is_long_session",
                expression="$session_duration > 60",
            )
        self.team.test_account_filters = test_account_filters
        self.team.save()
        conversion_goal: ActionConversionGoal | CustomEventConversionGoal | None = None
        if goal == "custom_event":
            conversion_goal = CustomEventConversionGoal(customEventName="signed_up")
        elif goal is not None:
            action = create_action(
                team=self.team, name="Signed up", steps_json=[{"event": "signed_up", "properties": [goal]}]
            )
            conversion_goal = ActionConversionGoal(actionId=action.id)

        date_range = DateRange(date_from="2024-01-01", date_to="2024-01-02")
        filter_test_accounts = bool(test_account_filters)
        runner: WebStatsTableQueryRunner | WebOverviewQueryRunner
        if kind == "stats_table":
            runner = WebStatsTableQueryRunner(
                team=self.team,
                query=WebStatsTableQuery(
                    dateRange=date_range,
                    properties=properties,
                    breakdownBy=WebStatsBreakdown.PAGE,
                    filterTestAccounts=filter_test_accounts,
                    conversionGoal=conversion_goal,
                ),
            )
        else:
            runner = WebOverviewQueryRunner(
                team=self.team,
                query=WebOverviewQuery(
                    dateRange=date_range,
                    properties=properties,
                    filterTestAccounts=filter_test_accounts,
                    conversionGoal=conversion_goal,
                ),
            )

        with mock.patch.object(Database, "create_for", wraps=Database.create_for) as create_for:
            runner.calculate()

        assert create_for.called == builds_full_database


class TestFlagCallConversionGoalOnFlagEvaluationsOnly(ClickhouseTestMixin, APIBaseTest):
    @parameterized.expand(
        [
            ("overview_custom_event_goal", "overview", "custom_event"),
            ("overview_action_goal", "overview", "action"),
            ("overview_joined_custom_event_goal", "overview_joined", "custom_event"),
            ("stats_table_custom_event_goal", "stats_table", "custom_event"),
            ("stats_table_action_goal", "stats_table", "action"),
        ]
    )
    def test_counts_flag_calls_that_only_flag_evaluations_holds(self, _name: str, kind: str, goal: str) -> None:
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization,
            defaults={"flag_evaluations_mode": FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY},
        )
        person = _create_person(team_id=self.team.pk, distinct_ids=["visitor"])
        timestamp = datetime.now(UTC) - timedelta(hours=1)
        page = {
            "$session_id": str(uuid7(int(timestamp.timestamp() * 1000))),
            "$pathname": "/",
            "$current_url": "https://example.com/",
            "$host": "example.com",
        }
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="visitor",
            person_id=person.uuid,
            timestamp=timestamp,
            properties=page,
        )
        flush_persons_and_events()
        _create_flag_evaluations(
            self.team.pk,
            "checkout-flag",
            timestamp=timestamp + timedelta(minutes=1),
            distinct_id="visitor",
            person_id=person.uuid,
            properties=page,
        )

        conversion_goal: ActionConversionGoal | CustomEventConversionGoal
        if goal == "action":
            action = create_action(team=self.team, name="Flag called", steps_json=[{"event": "$feature_flag_called"}])
            conversion_goal = ActionConversionGoal(actionId=action.id)
        else:
            conversion_goal = CustomEventConversionGoal(customEventName="$feature_flag_called")
        date_range = DateRange(date_from="-7d")

        # The fast database counts the flag_evaluations row, so the runner never falls back to the full build.
        create_for = self.enterContext(mock.patch.object(Database, "create_for", wraps=Database.create_for))
        if kind in ("overview", "overview_joined"):
            # A session filter keeps the overview off the split conversion-goal path.
            properties = (
                [SessionPropertyFilter(key="$entry_pathname", value="/", operator=PropertyOperator.EXACT)]
                if kind == "overview_joined"
                else []
            )
            overview = WebOverviewQueryRunner(
                team=self.team,
                query=WebOverviewQuery(dateRange=date_range, properties=properties, conversionGoal=conversion_goal),
            ).calculate()
            values = {item.key: item.value for item in overview.results}
            assert (values["total conversions"], values["unique conversions"]) == (1, 1)
        else:
            stats = WebStatsTableQueryRunner(
                team=self.team,
                query=WebStatsTableQuery(
                    dateRange=date_range,
                    properties=[],
                    breakdownBy=WebStatsBreakdown.PAGE,
                    conversionGoal=conversion_goal,
                ),
            ).calculate()
            assert stats.columns is not None
            (row,) = stats.results
            total = row[stats.columns.index("context.columns.total_conversions")]
            unique = row[stats.columns.index("context.columns.unique_conversions")]
            assert (total[0], unique[0]) == (1, 1)

        create_for.assert_not_called()


class TestWebAnalyticsQueryExecutedEvent(ClickhouseTestMixin, APIBaseTest):
    def test_query_executed_event_carries_shape_key_ignoring_range_compare_and_precompute_toggle(self) -> None:
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="-30d"),
            compareFilter=CompareFilter(compare=True),
            properties=[],
            useWebAnalyticsPrecompute=True,
        )

        with mock.patch("posthog.hogql_queries.query_runner.report_user_or_team_action") as report:
            WebOverviewQueryRunner(team=self.team, query=query).run()

        (props,) = [c.args[1] for c in report.call_args_list if c.args[0] == "query executed"]
        expected = compute_shape_key(
            WebOverviewQuery(dateRange=DateRange(date_from="-7d"), properties=[]), self.team.timezone, []
        )
        assert props["shape_key"] == expected

    @parameterized.expand(
        [
            ("user_read", {}, True, True),
            ("warming_run", {"trigger": "webAnalyticsQueryWarming", "feature": Feature.CACHE_WARMUP}, True, False),
            ("digest_run", {"feature": Feature.DIGEST}, True, False),
            ("scheduled_workflow", {"kind": "temporal"}, True, False),
            ("switched_off", {}, False, False),
            ("setting_lookup_fails", {}, ConnectionError("database unavailable"), False),
        ]
    )
    def test_only_user_reads_enter_the_shape_read_history(
        self, name: str, tags: dict[str, Any], enabled: bool | Exception, recorded: bool
    ) -> None:
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="-7d"),
            properties=[EventPropertyFilter(key="$host", value=name, operator=PropertyOperator.EXACT)],
        )

        if tags:
            tag_queries(team_id=self.team.pk, **tags)
        try:
            with (
                override_instance_config("WEB_ANALYTICS_SHAPE_READ_HISTORY_ENABLED", enabled is True),
                mock.patch(
                    "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.get_instance_setting",
                    side_effect=enabled if isinstance(enabled, Exception) else None,
                    return_value=enabled,
                ),
            ):
                response = WebOverviewQueryRunner(team=self.team, query=query).run()
        finally:
            reset_query_tags()

        history = shape_read_hours(team_id=self.team.pk, now=datetime.now(UTC))
        assert response is not None
        assert (compute_shape_key(query, self.team.timezone, []) in history) is recorded


class TestSessionRestrictionPays(SimpleTestCase):
    @parameterized.expand(
        [
            ("sessions_mostly_without_web_events", 5_000_000, 77_000_000, False, True),
            ("selective_filter", 100_000, 4_000_000, False, True),
            ("events_match_most_sessions", 1_000_000, 1_600_000, False, False),
            ("too_few_sessions_to_save_work", 50_000, 1_500_000, False, False),
            ("id_set_too_large_to_ship", 12_000_000, 100_000_000, False, False),
            ("fresh_count_just_under_the_cap", 9_900_000, 100_000_000, False, True),
            ("cached_count_just_under_the_cap", 9_900_000, 100_000_000, True, False),
            ("cached_count_well_under_the_cap", 5_000_000, 77_000_000, True, True),
            ("empty_range", 0, 0, False, False),
            ("failed_count", None, 10_000_000, False, False),
        ]
    )
    def test_decision(
        self, _name: str, matching: Optional[int], in_range: Optional[int], cached: bool, expected: bool
    ) -> None:
        assert session_restriction_pays(matching, in_range, cached=cached) is expected


@time_machine.travel("2026-12-05T12:00:00Z", tick=False)
class TestWebAnalyticsSessionTableVersion(APIBaseTest):
    @parameterized.expand(
        [
            ("previous_period_inside_coverage", "-7d", CompareFilter(compare=True), SessionTableVersion.V3),
            ("previous_period_before_coverage", "-60d", CompareFilter(compare=True), SessionTableVersion.AUTO),
            ("year_over_year", "-7d", CompareFilter(compare=True, compare_to="-1y"), SessionTableVersion.AUTO),
        ]
    )
    def test_the_comparison_period_decides_the_sessions_table(
        self, _name: str, date_from: str, compare_filter: CompareFilter, expected: SessionTableVersion
    ) -> None:
        self.team.created_at = datetime(2024, 1, 1, tzinfo=UTC)
        self.team.save()

        with (
            mock.patch("posthog.hogql.modifiers.is_cloud", return_value=True),
            mock.patch(
                "posthog.ph_client.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: key == "sessions-v3-rollout",
            ),
            override_settings(CLOUD_DEPLOYMENT="US"),
        ):
            runner = WebOverviewQueryRunner(
                team=self.team,
                query=WebOverviewQuery(
                    dateRange=DateRange(date_from=date_from), compareFilter=compare_filter, properties=[]
                ),
            )
            build_version = dimensional_insert_modifiers(self.team).sessionTableVersion

        assert runner.modifiers.sessionTableVersion == expected
        # The dimensional tables are built on v3, so a read inside the coverage matches them and a read before it
        # falls back to the live query.
        assert build_version == SessionTableVersion.V3
