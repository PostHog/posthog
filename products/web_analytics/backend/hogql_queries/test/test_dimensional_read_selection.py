import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.schema import (
    CustomChannelCondition,
    CustomChannelField,
    CustomChannelOperator,
    CustomChannelRule,
    DateRange,
    EventPropertyFilter,
    FilterLogicalOperator,
    HogQLQueryModifiers,
    HogQLQueryResponse,
    MaterializationMode,
    PersonsOnEventsMode,
    PropertyOperator,
    SessionPropertyFilter,
    SessionTableVersion,
    WebAnalyticsOrderByDirection,
    WebAnalyticsOrderByFields,
    WebAnalyticsQueryModifiers,
    WebStatsBreakdown,
    WebStatsTableQuery,
)

from posthog.hogql import ast
from posthog.hogql.visitor import TraversingVisitor

from posthog.clickhouse.query_tagging import get_query_tag_value, reset_query_tags

from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import LazyComputationResult
from products.web_analytics.backend.hogql_queries.stats_table import WebStatsTableQueryRunner
from products.web_analytics.backend.hogql_queries.web_dimensional_precompute import (
    WEB_BOUNCES_DIMENSIONAL_READ_TABLE,
    WEB_STATS_DIMENSIONAL_READ_TABLE,
    DimensionalJobIds,
    dimensional_job_ids,
)
from products.web_analytics.backend.hogql_queries.web_dimensional_read import (
    DIMENSIONAL_INELIGIBLE_REASON_TAG,
    DIMENSIONAL_TOP_K_PATHS,
    DIMENSIONAL_TOP_K_PHASE_1_MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY,
    WEB_ANALYTICS_DIMENSIONAL_READS_DISABLED_FLAG,
    WEB_ANALYTICS_DIMENSIONAL_TOP_K_PATHS_FLAG,
    WEB_ANALYTICS_QUERY_MODIFIERS_FLAG,
    DimensionalIneligibleReason,
    DimensionalStatsTableQueryBuilder,
    ready_dimensional_job_ids,
)

_READ = "products.web_analytics.backend.hogql_queries.web_dimensional_read"
_STATS_TABLE = "products.web_analytics.backend.hogql_queries.stats_table"
_PRECOMPUTE = "products.web_analytics.backend.hogql_queries.web_dimensional_precompute"
_STATS_IDS = [uuid.uuid4()]
_BOUNCES_IDS = [uuid.uuid4()]
_JOB_IDS = DimensionalJobIds(stats=_STATS_IDS, bounces=_BOUNCES_IDS)
_BOTH_TABLES = (WEB_STATS_DIMENSIONAL_READ_TABLE, WEB_BOUNCES_DIMENSIONAL_READ_TABLE)
_NEW_YORK = ZoneInfo("America/New_York")
_SESSIONS_V3_FLOOR = datetime(2026, 2, 15, tzinfo=UTC)
_TEST_ACCOUNT_FILTERS = [{"key": "email", "value": "@example.com", "operator": "not_icontains", "type": "person"}]
_CUSTOM_CHANNEL_RULES = [
    CustomChannelRule(
        id="docs",
        channel_type="Docs",
        combiner=FilterLogicalOperator.AND_,
        items=[
            CustomChannelCondition(
                id="url",
                key=CustomChannelField.URL,
                op=CustomChannelOperator.ICONTAINS,
                value="/docs",
            )
        ],
    )
]
# Through the end of March 31, this spans 32 calendar days, one past a "last 30 days" range.
_OVER_A_MONTH = datetime(2026, 2, 28, tzinfo=_NEW_YORK)
_CHANNEL_FILTER = SessionPropertyFilter(key="$channel_type", value="Docs", operator=PropertyOperator.EXACT)


def _event_filter(key: str, value: str = "x") -> EventPropertyFilter:
    return EventPropertyFilter(key=key, value=value, operator=PropertyOperator.EXACT)


def _session_filter(key: str, value: str = "x") -> SessionPropertyFilter:
    return SessionPropertyFilter(key=key, value=value, operator=PropertyOperator.EXACT)


def _runner(
    opted_in: bool | None,
    compare_from: datetime | None = None,
    tz: ZoneInfo = _NEW_YORK,
    test_account_filters: list | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    compare_to: datetime | None = None,
    custom_channel_rules: list[CustomChannelRule] | None = None,
    breakdown_by: WebStatsBreakdown = WebStatsBreakdown.DEVICE_TYPE,
    team_id: int = 1,
    properties: list | None = None,
    kind: str = "WebStatsTableQuery",
    modifiers: HogQLQueryModifiers | None = None,
    top_k_paths: bool = False,
) -> MagicMock:
    runner = MagicMock()
    runner.team.pk = team_id
    runner.query.kind = kind
    runner.query.webQueryModifiers = (
        None
        if opted_in is None and not top_k_paths
        else WebAnalyticsQueryModifiers(useDimensionalTables=opted_in, useDimensionalTopKPaths=top_k_paths or None)
    )
    runner.query.properties = properties or []
    runner.query.breakdownBy = breakdown_by
    runner._effective_breakdown.return_value = breakdown_by
    runner.modifiers = modifiers or HogQLQueryModifiers(customChannelTypeRules=custom_channel_rules)
    runner._test_account_filters = test_account_filters or []
    # A project-local range: the current day in New York ends after the UTC now below.
    runner.query_date_range.date_from.return_value = date_from or datetime(2026, 3, 1, tzinfo=tz)
    runner.query_date_range.date_to.return_value = date_to or datetime(2026, 3, 31, 23, 59, 59, 999999, tzinfo=tz)
    if compare_from is None:
        runner.query_compare_to_date_range = None
    else:
        runner.query_compare_to_date_range.date_from.return_value = compare_from
        runner.query_compare_to_date_range.date_to.return_value = compare_to or (
            datetime(2026, 3, 1, tzinfo=compare_from.tzinfo) - timedelta(microseconds=1)
        )
    return runner


def _candidate_filters(query: ast.SelectQuery, candidates: list[str]) -> list[ast.CompareOperation]:
    class Finder(TraversingVisitor):
        def __init__(self) -> None:
            self.found: list[ast.CompareOperation] = []

        def visit_compare_operation(self, node: ast.CompareOperation) -> None:
            if node.op == ast.CompareOperationOp.In and node.right == ast.Constant(value=candidates):
                self.found.append(node)
            else:
                super().visit_compare_operation(node)

    finder = Finder()
    finder.visit(query)
    return finder.found


def _constant_values(node: ast.Expr) -> list:
    class Finder(TraversingVisitor):
        def __init__(self) -> None:
            self.found: list = []

        def visit_constant(self, node: ast.Constant) -> None:
            self.found.append(node.value)

    finder = Finder()
    finder.visit(node)
    return finder.found


def _top_k_builder(
    breakdown_by: WebStatsBreakdown,
    top_k_paths: bool = True,
    order_by: list | None = None,
    limit: int = 10,
    offset: int = 0,
) -> DimensionalStatsTableQueryBuilder:
    runner = _runner(True, breakdown_by=breakdown_by, top_k_paths=top_k_paths)
    runner.query_date_range.date_from.return_value = datetime(2026, 3, 1, tzinfo=UTC)
    runner.query.conversionGoal = None
    runner.query.includeHost = False
    runner.query.includeTrafficMetrics = False
    runner.query.includeBounceRate = breakdown_by != WebStatsBreakdown.EXIT_PAGE
    runner.query.doPathCleaning = False
    runner.query.orderBy = order_by
    runner.paginator.limit = limit
    runner.paginator.offset = offset or None
    runner._fill_fraction.return_value = None
    return DimensionalStatsTableQueryBuilder(runner, _JOB_IDS)


def _result(
    ready: bool, job_ids: list[uuid.UUID], stale: bool = False, computed_at: datetime | None = None
) -> LazyComputationResult:
    return LazyComputationResult(
        ready=ready, job_ids=job_ids if ready else [], stale=stale, computed_at=computed_at if ready else None
    )


@time_machine.travel(datetime(2026, 3, 31, 12, tzinfo=UTC), tick=False)
class TestDimensionalReadSelection(SimpleTestCase):
    def setUp(self) -> None:
        reset_query_tags()
        self.addCleanup(reset_query_tags)
        retention_patcher = patch(f"{_READ}.events_retention_months_for_team", return_value=None)
        self.retention_months = retention_patcher.start()
        self.addCleanup(retention_patcher.stop)
        insert_modifiers_patcher = patch(f"{_READ}.dimensional_insert_modifiers", return_value=HogQLQueryModifiers())
        insert_modifiers_patcher.start()
        self.addCleanup(insert_modifiers_patcher.stop)
        self.flags = {
            WEB_ANALYTICS_QUERY_MODIFIERS_FLAG: True,
            WEB_ANALYTICS_DIMENSIONAL_READS_DISABLED_FLAG: False,
            WEB_ANALYTICS_DIMENSIONAL_TOP_K_PATHS_FLAG: False,
        }
        flag_patcher = patch(
            f"{_READ}.feature_enabled_or_false", side_effect=lambda key, *args, **kwargs: self.flags[key]
        )
        self.flag_enabled = flag_patcher.start()
        self.addCleanup(flag_patcher.stop)

    @parameterized.expand(
        [
            ("no_compare", None, _NEW_YORK, datetime(2026, 3, 1, 5, tzinfo=UTC)),
            (
                "compare_period_widens_start",
                datetime(2026, 2, 1, tzinfo=_NEW_YORK),
                _NEW_YORK,
                datetime(2026, 2, 1, 5, tzinfo=UTC),
            ),
            ("whole_hour_east_of_utc", None, ZoneInfo("Asia/Tokyo"), datetime(2026, 2, 28, 15, tzinfo=UTC)),
        ]
    )
    def test_opted_in_query_checks_the_utc_range_up_to_now(self, _name, compare_from, tz, expected_start):
        with (
            patch(f"{_READ}.team_has_property_access_rules", return_value=False),
            patch(f"{_READ}.dimensional_job_ids", return_value=_JOB_IDS) as mock_job_ids,
        ):
            assert ready_dimensional_job_ids(_runner(True, compare_from, tz=tz), _BOTH_TABLES) == _JOB_IDS

        _team, start, end = mock_job_ids.call_args.args
        assert (start, end) == (expected_start, datetime(2026, 3, 31, 12, tzinfo=UTC))
        assert start.tzinfo == UTC and end.tzinfo == UTC

    @parameterized.expand(
        [
            ("opted_out", _runner(False), False, _JOB_IDS, None),
            ("property_access_rules", _runner(True), True, _JOB_IDS, DimensionalIneligibleReason.PROPERTY_ACCESS_RULES),
            (
                "test_account_filters",
                _runner(True, test_account_filters=_TEST_ACCOUNT_FILTERS),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.TEST_ACCOUNT_FILTERS,
            ),
            (
                "half_hour_timezone",
                _runner(True, tz=ZoneInfo("Asia/Kolkata")),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PARTIAL_HOUR_RANGE,
            ),
            (
                "half_hour_timezone_in_compare_period_only",
                _runner(True, compare_from=datetime(2026, 2, 1, tzinfo=ZoneInfo("Asia/Kolkata"))),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PARTIAL_HOUR_RANGE,
            ),
            (
                "start_inside_an_hour",
                _runner(
                    True,
                    date_from=datetime(2026, 3, 1, 10, 30, tzinfo=UTC),
                    date_to=datetime(2026, 3, 1, 11, 59, 59, 999999, tzinfo=UTC),
                ),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PARTIAL_HOUR_RANGE,
            ),
            (
                "past_end_inside_an_hour",
                _runner(
                    True,
                    date_from=datetime(2026, 3, 1, 10, tzinfo=UTC),
                    date_to=datetime(2026, 3, 1, 11, 30, tzinfo=UTC),
                ),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PARTIAL_HOUR_RANGE,
            ),
            (
                "past_end_on_an_hour_boundary",
                _runner(
                    True,
                    date_from=datetime(2026, 3, 1, 10, tzinfo=UTC),
                    date_to=datetime(2026, 3, 1, 11, tzinfo=UTC),
                ),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PARTIAL_HOUR_RANGE,
            ),
            (
                "compare_end_inside_an_hour",
                _runner(
                    True,
                    compare_from=datetime(2026, 2, 1, tzinfo=_NEW_YORK),
                    compare_to=datetime(2026, 2, 28, 23, 59, 59, tzinfo=_NEW_YORK),
                ),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PARTIAL_HOUR_RANGE,
            ),
            (
                "page_breakdown_over_a_month",
                _runner(True, breakdown_by=WebStatsBreakdown.PAGE, date_from=_OVER_A_MONTH),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PATH_BREAKDOWN_RANGE,
            ),
            (
                "entry_page_breakdown_over_a_month",
                _runner(True, breakdown_by=WebStatsBreakdown.INITIAL_PAGE, date_from=_OVER_A_MONTH),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PATH_BREAKDOWN_RANGE,
            ),
            (
                "exit_page_breakdown_over_a_month",
                _runner(True, breakdown_by=WebStatsBreakdown.EXIT_PAGE, date_from=_OVER_A_MONTH),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PATH_BREAKDOWN_RANGE,
            ),
            (
                "page_directory_over_a_month",
                _runner(True, kind="WebPageDirectoryQuery", date_from=_OVER_A_MONTH),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PAGE_TILE_RANGE,
            ),
            (
                "page_breakdown_with_a_compare_period_over_a_week",
                _runner(
                    True,
                    breakdown_by=WebStatsBreakdown.PAGE,
                    date_from=datetime(2026, 3, 24, tzinfo=_NEW_YORK),
                    compare_from=datetime(2026, 3, 14, tzinfo=_NEW_YORK),
                    compare_to=datetime(2026, 3, 24, tzinfo=_NEW_YORK) - timedelta(microseconds=1),
                ),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.PATH_BREAKDOWN_RANGE,
            ),
            ("not_ready", _runner(True), False, None, DimensionalIneligibleReason.NOT_READY),
            (
                "lookup_fails",
                _runner(True),
                False,
                RuntimeError("postgres down"),
                DimensionalIneligibleReason.LOOKUP_FAILED,
            ),
            (
                "event_referring_domain_filter",
                _runner(True, properties=[_event_filter("$referring_domain", "example.com")]),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.INEXACT_PROPERTY_FILTER,
            ),
            (
                "entry_gclid_value_filter",
                _runner(True, properties=[_session_filter("$entry_gclid")]),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.INEXACT_PROPERTY_FILTER,
            ),
            (
                "entry_fbclid_value_filter",
                _runner(True, properties=[_session_filter("$entry_fbclid")]),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.INEXACT_PROPERTY_FILTER,
            ),
            (
                "browser_version_filter",
                _runner(True, properties=[_event_filter("$browser_version")]),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.INEXACT_PROPERTY_FILTER,
            ),
            (
                "os_version_filter",
                _runner(True, properties=[_event_filter("$os_version")]),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.INEXACT_PROPERTY_FILTER,
            ),
            (
                "country_name_filter",
                _runner(True, properties=[_event_filter("$geoip_country_name")]),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.INEXACT_PROPERTY_FILTER,
            ),
            (
                "time_zone_filter",
                _runner(True, properties=[_event_filter("$geoip_time_zone")]),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.INEXACT_PROPERTY_FILTER,
            ),
            (
                "persons_on_events_mode_differs_from_the_build",
                _runner(True, modifiers=HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.DISABLED)),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.MODIFIER_OVERRIDE,
            ),
            (
                "materialization_mode_differs_from_the_build",
                _runner(
                    True,
                    modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.LEGACY_NULL_AS_STRING),
                ),
                False,
                _JOB_IDS,
                DimensionalIneligibleReason.MODIFIER_OVERRIDE,
            ),
        ]
    )
    def test_query_falls_back(self, _name, runner, has_rules, job_ids, reason):
        with (
            patch(f"{_READ}.team_has_property_access_rules", return_value=has_rules),
            patch(f"{_READ}.dimensional_job_ids", side_effect=[job_ids]),
        ):
            assert ready_dimensional_job_ids(runner, _BOTH_TABLES) is None

        assert get_query_tag_value(DIMENSIONAL_INELIGIBLE_REASON_TAG) == reason

    def test_served_query_clears_the_reason_an_earlier_read_tagged(self):
        with (
            patch(f"{_READ}.team_has_property_access_rules", return_value=False),
            patch(f"{_READ}.dimensional_job_ids", side_effect=[None, _JOB_IDS]),
        ):
            assert ready_dimensional_job_ids(_runner(True), _BOTH_TABLES) is None
            assert get_query_tag_value(DIMENSIONAL_INELIGIBLE_REASON_TAG) == DimensionalIneligibleReason.NOT_READY
            assert ready_dimensional_job_ids(_runner(True), _BOTH_TABLES) == _JOB_IDS

        assert get_query_tag_value(DIMENSIONAL_INELIGIBLE_REASON_TAG) is None

    @parameterized.expand(
        [
            ("page_breakdown_over_the_last_7_days", WebStatsBreakdown.PAGE, "WebStatsTableQuery", 2, 8, True),
            (
                "entry_page_breakdown_over_the_last_7_days",
                WebStatsBreakdown.INITIAL_PAGE,
                "WebStatsTableQuery",
                2,
                8,
                True,
            ),
            ("exit_page_breakdown_over_the_last_7_days", WebStatsBreakdown.EXIT_PAGE, "WebStatsTableQuery", 2, 8, True),
            ("page_breakdown_over_a_week", WebStatsBreakdown.PAGE, "WebStatsTableQuery", 2, 9, False),
            ("page_breakdown_over_the_last_30_days", WebStatsBreakdown.PAGE, "WebStatsTableQuery", 2, 31, False),
            (
                "entry_page_breakdown_over_the_last_30_days",
                WebStatsBreakdown.INITIAL_PAGE,
                "WebStatsTableQuery",
                2,
                31,
                False,
            ),
            (
                "exit_page_breakdown_over_the_last_30_days",
                WebStatsBreakdown.EXIT_PAGE,
                "WebStatsTableQuery",
                2,
                31,
                False,
            ),
            ("page_directory_over_the_last_7_days", WebStatsBreakdown.PAGE, "WebPageDirectoryQuery", 2, 8, True),
            ("page_directory_over_the_last_14_days", WebStatsBreakdown.PAGE, "WebPageDirectoryQuery", 2, 15, True),
            ("page_directory_over_the_last_30_days", WebStatsBreakdown.PAGE, "WebPageDirectoryQuery", 2, 31, True),
            ("page_directory_over_a_month", WebStatsBreakdown.PAGE, "WebPageDirectoryQuery", 2, 32, False),
            ("many_paths_team_over_the_last_14_days", WebStatsBreakdown.PAGE, "WebPageDirectoryQuery", 1589, 15, True),
            ("many_paths_team_over_a_month", WebStatsBreakdown.PAGE, "WebPageDirectoryQuery", 1589, 32, False),
            ("device_breakdown_over_a_month", WebStatsBreakdown.DEVICE_TYPE, "WebStatsTableQuery", 2, 32, True),
        ]
    )
    def test_page_directory_serves_up_to_30_days_and_path_breakdowns_up_to_7(
        self, _name, breakdown_by, kind, team_id, calendar_days, serves
    ):
        date_from = datetime(2026, 4, 1, tzinfo=_NEW_YORK) - timedelta(days=calendar_days)
        runner = _runner(
            True,
            breakdown_by=breakdown_by,
            kind=kind,
            team_id=team_id,
            date_from=date_from,
            compare_from=date_from - timedelta(days=calendar_days),
            compare_to=date_from - timedelta(microseconds=1),
        )
        with (
            patch(f"{_READ}.team_has_property_access_rules", return_value=False),
            patch(f"{_READ}.dimensional_job_ids", return_value=_JOB_IDS),
        ):
            assert ready_dimensional_job_ids(runner, _BOTH_TABLES) == (_JOB_IDS if serves else None)

    @parameterized.expand(
        [
            ("page_breakdown_over_8_days", WebStatsBreakdown.PAGE, 8, None),
            ("page_breakdown_over_9_days", WebStatsBreakdown.PAGE, 9, DimensionalIneligibleReason.PATH_BREAKDOWN_RANGE),
        ]
    )
    def test_top_k_paths_keep_the_path_breakdown_range_cap(self, _name, breakdown_by, calendar_days, reason):
        date_from = datetime(2026, 4, 1, tzinfo=_NEW_YORK) - timedelta(days=calendar_days)
        runner = _runner(True, breakdown_by=breakdown_by, date_from=date_from, top_k_paths=True)
        with (
            patch(f"{_READ}.team_has_property_access_rules", return_value=False),
            patch(f"{_READ}.dimensional_job_ids", return_value=_JOB_IDS),
        ):
            assert ready_dimensional_job_ids(runner, _BOTH_TABLES) == (_JOB_IDS if reason is None else None)
        assert get_query_tag_value(DIMENSIONAL_INELIGIBLE_REASON_TAG) == reason

    @parameterized.expand(
        [
            ("unset_follows_the_flag_on", None, True, True),
            ("unset_follows_the_flag_off", None, False, False),
            ("requested_overrides_the_flag", True, False, True),
            ("opted_out_overrides_the_flag", False, True, False),
        ]
    )
    def test_top_k_paths_are_gated_by_the_project_flag(self, _name, requested, flag_on, wants):
        self.flags[WEB_ANALYTICS_DIMENSIONAL_TOP_K_PATHS_FLAG] = flag_on
        builder = _top_k_builder(WebStatsBreakdown.PAGE)
        builder.runner.query.webQueryModifiers = WebAnalyticsQueryModifiers(
            useDimensionalTables=True, useDimensionalTopKPaths=requested
        )
        assert builder.wants_top_k_paths() == wants

    @parameterized.expand(
        [
            ("page_breakdown", WebStatsBreakdown.PAGE, True, None, 10, 0, True),
            ("entry_page_breakdown", WebStatsBreakdown.INITIAL_PAGE, True, None, 10, 0, True),
            ("exit_page_breakdown", WebStatsBreakdown.EXIT_PAGE, True, None, 10, 0, True),
            (
                "ordered_by_views",
                WebStatsBreakdown.PAGE,
                True,
                [WebAnalyticsOrderByFields.VIEWS, WebAnalyticsOrderByDirection.DESC],
                10,
                0,
                True,
            ),
            ("not_requested", WebStatsBreakdown.PAGE, False, None, 10, 0, False),
            (
                "ordered_by_bounce_rate",
                WebStatsBreakdown.PAGE,
                True,
                [WebAnalyticsOrderByFields.BOUNCE_RATE, WebAnalyticsOrderByDirection.DESC],
                10,
                0,
                False,
            ),
            (
                "ascending_order",
                WebStatsBreakdown.PAGE,
                True,
                [WebAnalyticsOrderByFields.VISITORS, WebAnalyticsOrderByDirection.ASC],
                10,
                0,
                False,
            ),
            ("last_page_within_the_candidates", WebStatsBreakdown.PAGE, True, None, 10, 490, True),
            ("page_past_the_candidates", WebStatsBreakdown.PAGE, True, None, 10, 491, False),
            ("device_breakdown", WebStatsBreakdown.DEVICE_TYPE, True, None, 10, 0, False),
        ]
    )
    def test_top_k_paths_serve_only_pages_the_candidates_can_fill(
        self, _name, breakdown_by, top_k_paths, order_by, limit, offset, wants
    ):
        builder = _top_k_builder(breakdown_by, top_k_paths=top_k_paths, order_by=order_by, limit=limit, offset=offset)
        assert builder.wants_top_k_paths() == wants

    @parameterized.expand(
        [
            ("page_breakdown_filters_both_sides", WebStatsBreakdown.PAGE, 2),
            ("entry_page_breakdown_filters_both_sides", WebStatsBreakdown.INITIAL_PAGE, 2),
            ("exit_page_breakdown_has_no_bounce_join", WebStatsBreakdown.EXIT_PAGE, 1),
        ]
    )
    def test_top_k_paths_filter_the_read_to_the_candidates(self, _name, breakdown_by, expected_filters):
        builder = _top_k_builder(breakdown_by)
        candidates = builder.top_k_candidates_query()
        assert candidates.limit == ast.Constant(value=DIMENSIONAL_TOP_K_PATHS)
        assert candidates.select_from is not None and isinstance(candidates.select_from.table, ast.Field)
        assert candidates.select_from.table.chain == [WEB_STATS_DIMENSIONAL_READ_TABLE]
        assert candidates.where == builder.get_query().where

        builder.set_top_k_candidates([["/a", 900, 1500], ["/b", 300, 1500]])
        query = builder.get_query()

        filters = _candidate_filters(query, ["/a", "/b"])
        assert len(filters) == expected_filters
        assert all(isinstance(f.left, ast.Call) for f in filters)

    def test_top_k_paths_keep_the_null_exit_page_candidate(self):
        builder = _top_k_builder(WebStatsBreakdown.EXIT_PAGE)
        builder.set_top_k_candidates([["/a", 900, 1800], [None, 600, 1800], ["/b", 300, 1800]])
        query = builder.get_query()

        assert query.where is not None and isinstance(query.where, ast.And)
        membership = query.where.exprs[-1]
        assert isinstance(membership, ast.Or)
        in_candidates, is_null = membership.exprs
        assert _candidate_filters(query, ["/a", "/b"]) == [in_candidates]
        assert isinstance(in_candidates, ast.CompareOperation)
        assert isinstance(is_null, ast.CompareOperation) and is_null.right == ast.Constant(value=None)
        assert is_null.op == ast.CompareOperationOp.Eq and is_null.left == in_candidates.left

    @parameterized.expand(
        [
            ("last_shown_row_beats_the_last_candidate", 500, [[8000], [5000], [600]], "visitors", True),
            ("last_shown_row_ties_the_last_candidate", 500, [[8000], [5000], [500]], "visitors", False),
            ("last_shown_row_below_the_last_candidate", 500, [[8000], [5000], [499]], "visitors", False),
            ("later_page_uses_its_own_last_row", 500, [[499], [498]], "visitors", False),
            ("fewer_candidates_than_k_is_exact", None, [[1], [0]], "visitors", True),
            ("views_order_checks_views", 500, [[9000], [8000]], "views", True),
            ("views_order_checks_views_not_visitors", 500, [[9000], [400]], "views", False),
        ]
    )
    def test_top_k_bound_falls_back_when_a_hidden_path_could_reach_the_page(
        self, _name, last_candidate_views, metric_values, order_field, holds
    ):
        order_by = (
            [WebAnalyticsOrderByFields.VIEWS, WebAnalyticsOrderByDirection.DESC] if order_field == "views" else None
        )
        builder = _top_k_builder(WebStatsBreakdown.PAGE, order_by=order_by)
        rows = [["/x", i, 10**6] for i in range(DIMENSIONAL_TOP_K_PATHS if last_candidate_views is not None else 2)]
        if last_candidate_views is not None:
            rows[-1][1] = last_candidate_views
        builder.set_top_k_candidates(rows)
        columns = ["context.columns.breakdown_value", "context.columns.visitors", "context.columns.views"]
        results = [
            [
                "/p",
                (v[0], None) if order_field == "visitors" else (10**9, None),
                (v[0], None) if order_field == "views" else (10**9, None),
            ]
            for v in metric_values
        ]
        assert builder.top_k_bound_holds(results, columns) == holds

    @parameterized.expand(
        [
            ("team_on_and_request_unset", None, True, True, False, True),
            ("team_off_and_request_unset_with_the_modifiers_flag", None, False, True, False, True),
            ("team_off_and_request_unset_without_the_modifiers_flag", None, False, False, False, False),
            ("team_on_and_request_opts_out", False, True, True, False, False),
            ("team_off_and_request_opts_in_with_the_modifiers_flag", True, False, True, False, True),
            ("team_off_and_request_opts_in_without_the_modifiers_flag", True, False, False, False, False),
            ("team_on_and_request_opts_in_without_the_modifiers_flag", True, True, False, False, True),
            ("team_on_and_reads_disabled", None, True, True, True, False),
            ("request_opts_in_and_reads_disabled", True, False, True, True, False),
        ]
    )
    def test_opt_in_follows_the_request_then_the_writer_team_list(
        self, _name, requested, enrolled, modifiers_flag, reads_disabled, serves
    ):
        self.flags[WEB_ANALYTICS_QUERY_MODIFIERS_FLAG] = modifiers_flag
        self.flags[WEB_ANALYTICS_DIMENSIONAL_READS_DISABLED_FLAG] = reads_disabled
        runner = _runner(requested)
        with (
            patch(f"{_READ}.dimensional_team_ids", return_value=[runner.team.pk] if enrolled else []),
            patch(f"{_READ}.team_has_property_access_rules", return_value=False),
            patch(f"{_READ}.dimensional_job_ids", return_value=_JOB_IDS) as mock_job_ids,
        ):
            assert ready_dimensional_job_ids(runner, _BOTH_TABLES) == (_JOB_IDS if serves else None)

        assert mock_job_ids.called == serves

    @parameterized.expand(
        [
            ("retention_not_enforced", _runner(True, compare_from=datetime(2026, 2, 1, tzinfo=_NEW_YORK)), None, True),
            ("both_periods_inside_retention", _runner(True), 1, True),
            (
                "stats_table_pathname_filter",
                _runner(True, properties=[_event_filter("$pathname", "/pricing")]),
                None,
                True,
            ),
            (
                "overview_pathname_filter",
                _runner(True, kind="WebOverviewQuery", properties=[_event_filter("$pathname", "/pricing")]),
                None,
                True,
            ),
            (
                "compare_period_crosses_retention",
                _runner(True, compare_from=datetime(2026, 2, 1, tzinfo=_NEW_YORK)),
                1,
                False,
            ),
            (
                "custom_channel_rules_differ_from_the_build",
                _runner(True, custom_channel_rules=_CUSTOM_CHANNEL_RULES),
                None,
                False,
            ),
            ("sessions_v3_after_the_floor", _runner(True), None, True, SessionTableVersion.V3),
            (
                "sessions_v3_compare_period_before_the_floor",
                _runner(True, compare_from=datetime(2026, 2, 1, tzinfo=_NEW_YORK)),
                None,
                False,
                SessionTableVersion.V3,
            ),
            ("sessions_v3_region_without_a_backfill", _runner(True), None, False, SessionTableVersion.V3, "EU"),
            (
                "sessions_v2_before_the_v3_floor",
                _runner(True, compare_from=datetime(2026, 2, 1, tzinfo=_NEW_YORK)),
                None,
                True,
                SessionTableVersion.V2,
            ),
        ]
    )
    def test_query_serves_only_inside_retention_sessions_coverage_and_channel_rules(
        self,
        _name,
        runner,
        retention_months,
        serves,
        session_table_version=SessionTableVersion.AUTO,
        region="US",
    ):
        self.retention_months.return_value = retention_months
        build_modifiers = HogQLQueryModifiers(sessionTableVersion=session_table_version)
        runner.modifiers.sessionTableVersion = session_table_version
        with (
            patch(f"{_READ}.team_has_property_access_rules", return_value=False),
            patch(f"{_READ}.dimensional_job_ids", return_value=_JOB_IDS),
            patch(f"{_READ}.dimensional_insert_modifiers", return_value=build_modifiers),
            patch(f"{_PRECOMPUTE}.is_cloud", return_value=True),
            patch.dict(f"{_PRECOMPUTE}.SESSIONS_V3_COVERAGE_START_BY_REGION", {"US": _SESSIONS_V3_FLOOR}, clear=True),
            override_settings(CLOUD_DEPLOYMENT=region),
        ):
            assert ready_dimensional_job_ids(runner, _BOTH_TABLES) == (_JOB_IDS if serves else None)

    @parameterized.expand(
        [
            ("both_ready", _BOTH_TABLES, _result(True, _STATS_IDS), _result(True, _BOUNCES_IDS), _JOB_IDS),
            ("stats_gap", _BOTH_TABLES, _result(False, _STATS_IDS), _result(True, _BOUNCES_IDS), None),
            ("bounces_gap", _BOTH_TABLES, _result(True, _STATS_IDS), _result(False, _BOUNCES_IDS), None),
            (
                "bounces_only_ignores_a_stats_gap",
                (WEB_BOUNCES_DIMENSIONAL_READ_TABLE,),
                _result(False, _STATS_IDS),
                _result(True, _BOUNCES_IDS),
                DimensionalJobIds(stats=None, bounces=_BOUNCES_IDS),
            ),
            (
                "stale_job_and_oldest_computed_at",
                _BOTH_TABLES,
                _result(True, _STATS_IDS, computed_at=datetime(2026, 3, 2, 10, tzinfo=UTC)),
                _result(True, _BOUNCES_IDS, stale=True, computed_at=datetime(2026, 3, 2, 9, tzinfo=UTC)),
                DimensionalJobIds(
                    stats=_STATS_IDS,
                    bounces=_BOUNCES_IDS,
                    stale=True,
                    computed_at=datetime(2026, 3, 2, 9, tzinfo=UTC),
                ),
            ),
        ]
    )
    def test_dimensional_job_ids_checks_only_the_requested_tables(
        self, _name, tables, stats_result, bounces_result, expected
    ):
        modifiers = HogQLQueryModifiers()
        with (
            patch(f"{_PRECOMPUTE}.ensure_web_stats_dimensional_precomputed", return_value=stats_result) as mock_stats,
            patch(
                f"{_PRECOMPUTE}.ensure_web_bounces_dimensional_precomputed", return_value=bounces_result
            ) as mock_bounces,
        ):
            assert (
                dimensional_job_ids(
                    MagicMock(),
                    datetime(2026, 3, 1, tzinfo=UTC),
                    datetime(2026, 3, 2, tzinfo=UTC),
                    tables=tables,
                    modifiers=modifiers,
                )
                == expected
            )

        assert mock_stats.called is (WEB_STATS_DIMENSIONAL_READ_TABLE in tables)
        for mock_ensure in (mock_stats, mock_bounces):
            if mock_ensure.called:
                assert mock_ensure.call_args.kwargs["run_inserts"] is False
                assert mock_ensure.call_args.kwargs["modifiers"] is modifiers

    @parameterized.expand(
        [
            ("stats", WEB_STATS_DIMENSIONAL_READ_TABLE, _STATS_IDS),
            ("bounces", WEB_BOUNCES_DIMENSIONAL_READ_TABLE, _BOUNCES_IDS),
        ]
    )
    def test_builder_reads_dimensional_tables_filtered_to_their_job_ids(self, _name, table_name, job_ids):
        runner = _runner(True)
        runner.query_date_range.date_from.return_value = datetime(2026, 3, 1, tzinfo=UTC)
        builder = DimensionalStatsTableQueryBuilder(runner, _JOB_IDS)

        assert (builder.stats_table, builder.bounces_table) == (
            WEB_STATS_DIMENSIONAL_READ_TABLE,
            WEB_BOUNCES_DIMENSIONAL_READ_TABLE,
        )
        job_id_filters = [
            expr
            for expr in builder._get_filters(table_name).exprs
            if isinstance(expr, ast.CompareOperation) and expr.op == ast.CompareOperationOp.In
        ]
        assert len(job_id_filters) == 1
        assert job_id_filters[0].left == ast.Field(chain=[table_name, "job_id"])
        assert job_id_filters[0].right == ast.Constant(value=[str(job_id) for job_id in job_ids])


_TOP_K_COLUMNS = [
    "context.columns.breakdown_value",
    "context.columns.visitors",
    "context.columns.views",
    "context.columns.bounce_rate",
    "context.columns.ui_fill_fraction",
]


def _page_rows(visitors: list[int]) -> list[list]:
    return [[f"/p{i}", (v, None), (v * 3, None), (0.5, None), 0.1] for i, v in enumerate(visitors)]


class TestTopKPathsFallbackWiring(BaseTest):
    @parameterized.expand(
        [
            ("bound_holds_serves_the_candidates", [900, 800, 700], 1),
            ("bound_fails_reruns_the_full_read", [900, 800, 10], 2),
        ]
    )
    def test_falls_back_to_the_full_read_when_a_hidden_path_could_reach_the_page(self, _name, visitors, reads):
        runner = WebStatsTableQueryRunner(
            team=self.team,
            query=WebStatsTableQuery(
                dateRange=DateRange(date_from="2026-03-01", date_to="2026-03-07"),
                properties=[],
                breakdownBy=WebStatsBreakdown.PAGE,
                includeBounceRate=True,
                limit=3,
                webQueryModifiers=WebAnalyticsQueryModifiers(useDimensionalTables=True, useDimensionalTopKPaths=True),
            ),
        )
        candidate_paths = [f"/c{i}" for i in range(DIMENSIONAL_TOP_K_PATHS)]
        candidates = [[path, 1000 - i, 777_777] for i, path in enumerate(candidate_paths)]
        with (
            patch(f"{_STATS_TABLE}.ready_dimensional_job_ids", return_value=_JOB_IDS),
            patch(
                f"{_STATS_TABLE}.execute_hogql_query", return_value=HogQLQueryResponse(results=candidates)
            ) as mock_candidates,
            patch(
                "posthog.hogql_queries.paginators.execute_hogql_query",
                return_value=HogQLQueryResponse(results=_page_rows(visitors), columns=_TOP_K_COLUMNS),
            ) as mock_read,
        ):
            response = runner.calculate()

        assert response.results is not None and len(response.results) == 3
        assert mock_read.call_count == reads
        assert (
            mock_candidates.call_args.kwargs["settings"].max_bytes_before_external_group_by
            == DIMENSIONAL_TOP_K_PHASE_1_MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY
        )
        top_k_read = mock_read.call_args_list[0].kwargs["query"]
        assert len(_candidate_filters(top_k_read, candidate_paths)) == 2
        fill_fraction = next(
            c for c in top_k_read.select if isinstance(c, ast.Alias) and c.alias == "context.columns.ui_fill_fraction"
        )
        assert 777_777 in _constant_values(fill_fraction)
        if reads == 2:
            assert _candidate_filters(mock_read.call_args_list[1].kwargs["query"], candidate_paths) == []
