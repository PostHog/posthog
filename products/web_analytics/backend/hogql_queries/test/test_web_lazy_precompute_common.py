import json
import time
from datetime import UTC, datetime, timedelta, timezone

import time_machine
from posthog.test.base import APIBaseTest, BaseTest, ClickhouseTestMixin
from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.utils import timezone as django_timezone

from parameterized import parameterized
from structlog.contextvars import get_contextvars

from posthog.schema import (
    CohortPropertyFilter,
    CompareFilter,
    CustomEventConversionGoal,
    DateRange,
    EventPropertyFilter,
    HogQLQueryModifiers,
    PersonPropertyFilter,
    PropertyOperator,
    SessionPropertyFilter,
    SessionTableVersion,
    WebAnalyticsPreComputeStrategy,
    WebOverviewQuery,
    WebStatsBreakdown,
    WebStatsTableQuery,
)

from posthog.hogql import ast

from posthog import redis
from posthog.clickhouse.query_tagging import Feature, get_query_tag_value, reset_query_tags, tags_context
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner, ExecutionMode
from posthog.models import Team
from posthog.models.event.new_events_schema import events_route_scope, new_events_schema_for_request
from posthog.redis import TEST_clear_clients

from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import (
    LazyComputationResult,
    TtlSchedule,
)
from products.cohorts.backend.models.cohort import Cohort
from products.web_analytics.backend.hogql_queries.stats_table import WebStatsTableQueryRunner
from products.web_analytics.backend.hogql_queries.web_analytics_lazy_precompute import can_use_lazy_precompute
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import (
    _VOLUME_FLOOR_LOCAL_CACHE,
    LAZY_MAX_WINDOW_DAYS,
    OOM_PIN_TTL_SECONDS,
    REVALIDATION_START_DELAY_SECONDS,
    REVALIDATION_TRIGGER,
    SESSION_SETTLING_SECONDS,
    STICKY_WARM_SHAPES_KEY,
    TEAM_SHAPE_SET_TTL_SECONDS,
    VOLUME_FLOOR_READY_KEY,
    VOLUME_FLOOR_TEAMS_KEY,
    BelowVolumeFloor,
    DateRangeOverMax,
    PerQueryOptedOut,
    PropertyAccessControlled,
    ReachesRetentionFloor,
    UnsupportedFilterType,
    _oom_pin_key,
    _sticky_team_count_key,
    _team_shape_set_key,
    check_common_eligibility,
    compute_filters_eligibility_hash,
    compute_shape_cap_key,
    enqueue_stale_revalidation,
    get_sticky_warm_shapes,
    handle_stale_served,
    host_filter_expr,
    is_precompute_enabled_for_team,
    is_team_above_volume_floor,
    is_team_oom_pinned,
    lazy_precompute_ineligible_reason,
    lazy_ttl_schedule,
    log_eligibility_outcome,
    pin_team_oom,
    publish_volume_floor_teams,
    record_sticky_warm_shape,
    try_reserve_precompute_shape,
    web_ensure_precomputed,
)
from products.web_analytics.backend.hogql_queries.web_overview import WebOverviewQueryRunner
from products.web_analytics.backend.hogql_queries.web_overview_lazy_precompute import ensure_web_overview_precomputed
from products.web_analytics.backend.hogql_queries.web_stats_lazy_precompute import (
    can_use_lazy_precompute as can_use_stats_lazy_precompute,
)
from products.web_analytics.backend.tasks.lazy_precompute_revalidation import REVALIDATION_EXPIRES_SECONDS

_COMMON = "products.web_analytics.backend.hogql_queries.web_lazy_precompute_common"


def _date_range() -> tuple[datetime, datetime]:
    return (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 8, tzinfo=UTC))


class TestIsPrecomputeEnabledForTeam(BaseTest):
    @mock.patch(f"{_COMMON}.is_org_feature_flag_enabled", return_value=False)
    def test_team_in_setting_bypasses_org_flag(self, flag) -> None:
        with override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[self.team.pk]):
            assert is_precompute_enabled_for_team(self.team) is True
        flag.assert_not_called()  # short-circuits before the flag is ever evaluated

    @override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[])
    @mock.patch(f"{_COMMON}.is_org_feature_flag_enabled", return_value=True)
    def test_team_not_in_setting_falls_back_to_enabled_flag(self, _flag) -> None:
        assert is_precompute_enabled_for_team(self.team) is True

    @override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[])
    @mock.patch(f"{_COMMON}.is_org_feature_flag_enabled", return_value=False)
    def test_team_not_in_setting_with_flag_off_is_ineligible(self, _flag) -> None:
        assert is_precompute_enabled_for_team(self.team) is False

    @override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[])
    @mock.patch(f"{_COMMON}.is_org_feature_flag_enabled", return_value=False)
    @mock.patch(f"{_COMMON}.is_background_warming_request", return_value=True)
    def test_background_warming_bypasses_org_flag(self, _warming, flag) -> None:
        # Without this bypass, the Dagster warmers (where flag evaluation is
        # unreliable) silently warm the raw path instead of building buckets.
        assert is_precompute_enabled_for_team(self.team) is True
        flag.assert_not_called()


class TestChannelModifiersShapeKey(BaseTest):
    def _runner(self, modifiers=None):
        from products.web_analytics.backend.hogql_queries.web_overview import WebOverviewQueryRunner

        query = WebOverviewQuery(
            dateRange=DateRange(date_from="-7d"),
            properties=[SessionPropertyFilter(key="$channel_type", value="Direct", operator=PropertyOperator.EXACT)],
        )
        query.modifiers = modifiers
        return WebOverviewQueryRunner(team=self.team, query=query)

    def test_semantic_overrides_key_apart_and_defaults_stay_stable(self) -> None:
        from posthog.schema import HogQLQueryModifiers

        from products.web_analytics.backend.hogql_queries.web_analytics_lazy_precompute import channel_rules_shape_key

        # Default requests must share one namespace across constructions, while a
        # request-controlled semantic override (the reviewers' bounce-threshold
        # example) must mint its own — never write into the shared buckets.
        default_key = channel_rules_shape_key(self._runner())
        assert channel_rules_shape_key(self._runner()) == default_key
        override_key = channel_rules_shape_key(self._runner(HogQLQueryModifiers(bounceRateDurationSeconds=42)))
        assert override_key != default_key


class TestLazyTtlSchedule(BaseTest):
    def test_schedule_caps_job_width_and_holds_old_days(self) -> None:
        # Every family reaches MAX_PRECOMPUTE_DAYS, so both guards must hold for
        # every family. Without max_window_days, `split_ranges_by_ttl` merges a
        # year-long span's default-band tail into ONE insert; without the long
        # default hold, annual shapes re-scan a year of events every time the
        # band expires.
        schedule = lazy_ttl_schedule(self.team)
        assert schedule.max_window_days == LAZY_MAX_WINDOW_DAYS
        assert schedule.default_ttl_seconds == 90 * 24 * 60 * 60


class TestCheckCommonEligibility(BaseTest):
    def _check(self, *, use_precompute, properties=None) -> None:
        check_common_eligibility(
            team=self.team,
            use_web_analytics_precompute=use_precompute,
            conversion_goal=None,
            sampling=None,
            modifiers=None,
            properties=properties or [],
            resolve_date_range=_date_range,
        )

    def test_enrolled_team_untouched_toggle_defaults_on(self) -> None:
        # Re-introducing the old opt-in requirement would silently send every
        # enrolled team without the UI toggle back to the raw path.
        with override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[self.team.pk]):
            self._check(use_precompute=None)
            with self.assertRaises(PerQueryOptedOut):
                self._check(use_precompute=False)

    @override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[])
    @mock.patch(f"{_COMMON}.is_org_feature_flag_enabled", return_value=True)
    def test_flag_enrolled_team_defaults_on_and_respects_opt_out(self, _flag) -> None:
        # The fleet-rollout path: enrollment via the org flag alone must grant
        # default-on reads, and the explicit opt-out must still be honored.
        self._check(use_precompute=None)
        with self.assertRaises(PerQueryOptedOut):
            self._check(use_precompute=False)

    def test_enrolled_team_accepts_arbitrary_filters(self) -> None:
        # The filter gate is loosened for every enrolled team: multiple, non-`$host`,
        # non-`exact` filters that the old restriction rejected must pass. Re-introducing
        # that restriction would silently send every filtered dashboard back to live.
        props = [
            EventPropertyFilter(key="$browser", value="Chrome", operator=PropertyOperator.EXACT),
            EventPropertyFilter(key="$os", value="Mac OS X", operator=PropertyOperator.IS_NOT),
        ]
        with override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[self.team.pk]):
            self._check(use_precompute=None, properties=props)

    @parameterized.expand(
        [
            ("session", SessionPropertyFilter(key="$session_duration", value=10, operator=PropertyOperator.GT)),
            ("cohort", CohortPropertyFilter(value=1)),
        ]
    )
    def test_session_and_cohort_filters_fall_through_to_live(self, _name, prop) -> None:
        # The userless precompute INSERT would apply these, but the live runners handle
        # session/cohort filters differently per family (web vitals drops them), so
        # precomputing them would serve a different population than the live fallback.
        with override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[self.team.pk]):
            with self.assertRaises(UnsupportedFilterType):
                self._check(use_precompute=None, properties=[prop])

    def test_person_filter_is_accepted(self) -> None:
        prop = PersonPropertyFilter(key="email", value="a@b.com", operator=PropertyOperator.EXACT)
        with override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[self.team.pk]):
            self._check(use_precompute=None, properties=[prop])

    @parameterized.expand(
        [
            # With 1-month retention at 2026-03-20 12:00 UTC, the build floor is 2026-02-25.
            ("not_enforced", False, "2026-02-01", None, True),
            ("current_period_reaches_floor", True, "2026-02-24", None, False),
            ("compare_period_reaches_floor", True, "2026-03-10", "2026-02-24", False),
            ("both_periods_after_floor", True, "2026-03-10", "2026-02-25", True),
        ]
    )
    def test_range_reaching_the_retention_floor_goes_live(
        self, _name: str, enforced: bool, date_from: str, compare_from: str | None, eligible: bool
    ) -> None:
        self.team.event_retention_months = 1
        self.team.save()

        def check() -> None:
            check_common_eligibility(
                team=self.team,
                use_web_analytics_precompute=None,
                conversion_goal=None,
                sampling=None,
                modifiers=None,
                properties=[],
                resolve_date_range=lambda: (
                    datetime.fromisoformat(date_from).replace(tzinfo=UTC),
                    datetime(2026, 3, 20, tzinfo=UTC),
                ),
                resolve_compare_date_from=lambda: (
                    datetime.fromisoformat(compare_from).replace(tzinfo=UTC) if compare_from else None
                ),
            )

        with (
            override_settings(
                WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[self.team.pk], EVENTS_DATA_RETENTION_ENFORCED=enforced
            ),
            time_machine.travel(datetime(2026, 3, 20, 12, tzinfo=UTC), tick=False),
        ):
            if eligible:
                check()
            else:
                with self.assertRaises(ReachesRetentionFloor):
                    check()

    @parameterized.expand([("no_compare", False, True), ("compare_reaches_floor", True, False)])
    def test_runner_gate_sends_a_floor_reaching_compare_period_live(
        self, _name: str, compare: bool, eligible: bool
    ) -> None:
        self.team.event_retention_months = 1
        self.team.save()
        runner = WebOverviewQueryRunner(
            query=WebOverviewQuery(
                dateRange=DateRange(date_from="2026-03-01", date_to="2026-03-19"),
                compareFilter=CompareFilter(compare=compare),
                properties=[],
            ),
            team=self.team,
        )
        with (
            override_settings(
                WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[self.team.pk], EVENTS_DATA_RETENTION_ENFORCED=True
            ),
            time_machine.travel(datetime(2026, 3, 20, 12, tzinfo=UTC), tick=False),
        ):
            assert can_use_lazy_precompute(runner, log_prefix="web_overview") is eligible

    @mock.patch(f"{_COMMON}.team_has_property_access_rules", return_value=True)
    def test_team_with_property_access_controls_falls_through_to_live(self, _mock) -> None:
        # Userless shared precompute can't honor per-user property restrictions, so a team
        # with property access controls must not precompute — the live path enforces them.
        with override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[self.team.pk]):
            with self.assertRaises(PropertyAccessControlled):
                self._check(use_precompute=None)


class TestEligibilityReasonTagging(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        reset_query_tags()

    def test_rejection_reason_is_tagged_then_cleared_once_a_gate_admits(self) -> None:
        log_eligibility_outcome(log_prefix="web_goals", team_id=self.team.pk, error=DateRangeOverMax(120))
        assert lazy_precompute_ineligible_reason(WebAnalyticsPreComputeStrategy.LIVE) == "DateRangeOverMax"

        log_eligibility_outcome(log_prefix="web_goals", team_id=self.team.pk, error=None)
        assert lazy_precompute_ineligible_reason(WebAnalyticsPreComputeStrategy.LIVE) is None

    @parameterized.expand(
        [
            (WebAnalyticsPreComputeStrategy.PRE_AGGREGATED,),
            (WebAnalyticsPreComputeStrategy.LAZY_PRECOMPUTE,),
        ]
    )
    def test_rejection_reason_is_dropped_when_another_strategy_serves_the_read(
        self, strategy: WebAnalyticsPreComputeStrategy
    ) -> None:
        # The lazy gate can refuse a read that the pre-aggregated tables then serve. Telemetry that
        # breaks down by the reason must not count such a read as live.
        log_eligibility_outcome(log_prefix="web_stats_table", team_id=self.team.pk, error=DateRangeOverMax(120))

        assert lazy_precompute_ineligible_reason(strategy) is None

    def test_a_remapped_breakdown_records_a_reason(self) -> None:
        # First-pageview attribution rewrites the breakdown and no family precomputes the rewritten
        # shape, so this gate refuses before any reason is recorded. Left silent, the read is
        # indistinguishable from one the owning family admitted but had no data for.
        runner = WebStatsTableQueryRunner(
            team=self.team,
            query=WebStatsTableQuery(
                dateRange=DateRange(date_from="-7d"),
                properties=[],
                breakdownBy=WebStatsBreakdown.INITIAL_UTM_SOURCE,
            ),
        )

        with mock.patch.object(
            WebStatsTableQueryRunner,
            "_first_pageview_attribution_enabled",
            new_callable=mock.PropertyMock,
            return_value=True,
        ):
            with override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[self.team.pk]):
                assert not can_use_stats_lazy_precompute(runner)

        assert lazy_precompute_ineligible_reason(WebAnalyticsPreComputeStrategy.LIVE) == "BreakdownRemapped"


class TestOwningLazyPrecomputeFamily(BaseTest):
    @parameterized.expand(
        [
            (
                "page with bounce rate",
                WebStatsTableQuery(
                    dateRange=DateRange(date_from="-7d"),
                    properties=[],
                    breakdownBy=WebStatsBreakdown.PAGE,
                    includeBounceRate=True,
                ),
                "paths",
            ),
            (
                "page with avg time and no bounce rate",
                WebStatsTableQuery(
                    dateRange=DateRange(date_from="-7d"),
                    properties=[],
                    breakdownBy=WebStatsBreakdown.PAGE,
                    includeAvgTimeOnPage=True,
                ),
                "paths",
            ),
            (
                "page with neither",
                WebStatsTableQuery(
                    dateRange=DateRange(date_from="-7d"), properties=[], breakdownBy=WebStatsBreakdown.PAGE
                ),
                "paths",
            ),
            (
                "page with a conversion goal",
                WebStatsTableQuery(
                    dateRange=DateRange(date_from="-7d"),
                    properties=[],
                    breakdownBy=WebStatsBreakdown.PAGE,
                    includeBounceRate=True,
                    conversionGoal=CustomEventConversionGoal(customEventName="signed_up"),
                ),
                "simple",
            ),
            (
                "entry page with bounce rate",
                WebStatsTableQuery(
                    dateRange=DateRange(date_from="-7d"),
                    properties=[],
                    breakdownBy=WebStatsBreakdown.INITIAL_PAGE,
                    includeBounceRate=True,
                ),
                "paths",
            ),
            (
                "entry page without bounce rate",
                WebStatsTableQuery(
                    dateRange=DateRange(date_from="-7d"), properties=[], breakdownBy=WebStatsBreakdown.INITIAL_PAGE
                ),
                "paths",
            ),
            (
                "frustration metrics",
                WebStatsTableQuery(
                    dateRange=DateRange(date_from="-7d"),
                    properties=[],
                    breakdownBy=WebStatsBreakdown.FRUSTRATION_METRICS,
                ),
                "frustration",
            ),
            (
                "previous page",
                WebStatsTableQuery(
                    dateRange=DateRange(date_from="-7d"), properties=[], breakdownBy=WebStatsBreakdown.PREVIOUS_PAGE
                ),
                "simple",
            ),
            (
                "browser",
                WebStatsTableQuery(
                    dateRange=DateRange(date_from="-7d"), properties=[], breakdownBy=WebStatsBreakdown.BROWSER
                ),
                "simple",
            ),
        ]
    )
    def test_family_mirrors_the_live_strategy_taxonomy(
        self, _name: str, query: WebStatsTableQuery, expected: str
    ) -> None:
        # The classifier hand-mirrors the family-level branches of `_get_strategy`, and drift is
        # silent either way: too narrow and a read consults a family that could never serve it, too
        # broad and it skips the family that can and loses the precompute hit.
        runner = WebStatsTableQueryRunner(team=self.team, query=query)

        assert runner._owning_lazy_precompute_family() == expected


class TestCacheKeyVariesWithRolloutState(BaseTest):
    _RUNNER_MOD = "products.web_analytics.backend.hogql_queries.web_analytics_query_runner"

    def _cache_key(self) -> str:
        runner = WebOverviewQueryRunner(
            team=self.team,
            query=WebOverviewQuery(dateRange=DateRange(date_from="-7d"), properties=[]),
        )
        identity = runner.get_query_identity()
        return f"{runner.get_cache_key()} {identity.query_hash} {identity.runtime_hash}"

    def _assert_only_the_runtime_changed(self, before: str, after: str) -> None:
        key_before, query_hash_before, runtime_hash_before = before.split(" ")
        key_after, query_hash_after, runtime_hash_after = after.split(" ")
        assert key_before != key_after
        assert query_hash_before == query_hash_after
        assert runtime_hash_before != runtime_hash_after

    def test_flipping_enrollment_changes_cache_key(self) -> None:
        # With default-on reads, disabling the rollout flag (the kill switch)
        # must invalidate cached precompute-produced results — otherwise a bad
        # rollout keeps serving from the result cache until it stales.
        with mock.patch(f"{self._RUNNER_MOD}.is_precompute_enabled_for_team", return_value=True):
            key_enabled = self._cache_key()
        with mock.patch(f"{self._RUNNER_MOD}.is_precompute_enabled_for_team", return_value=False):
            key_disabled = self._cache_key()
        self._assert_only_the_runtime_changed(key_enabled, key_disabled)

    def test_crossing_the_volume_floor_changes_cache_key(self) -> None:
        # A team crossing below the floor switches to the live path; the key must
        # change so a precompute-produced response is not served until it stales.
        with mock.patch(f"{self._RUNNER_MOD}.is_precompute_enabled_for_team", return_value=True):
            with mock.patch(f"{self._RUNNER_MOD}.is_team_above_volume_floor", return_value=True):
                key_above = self._cache_key()
            with mock.patch(f"{self._RUNNER_MOD}.is_team_above_volume_floor", return_value=False):
                key_below = self._cache_key()
        self._assert_only_the_runtime_changed(key_above, key_below)


class TestHostFilterExpr(BaseTest):
    def test_empty_properties_is_true_constant(self) -> None:
        expr = host_filter_expr([], team=self.team)
        assert isinstance(expr, ast.Constant)
        assert expr.value is True

    def test_translates_the_whole_filter_list(self) -> None:
        # Every filter must reach the AST via property_to_expr. A regression to the
        # old single-`$host` hand-built `equals` would keep only the first filter,
        # so a two-filter query would silently share a cache key with a one-filter one.
        props = [
            EventPropertyFilter(key="$browser", value="Chrome", operator=PropertyOperator.EXACT),
            EventPropertyFilter(key="$os", value="Mac OS X", operator=PropertyOperator.EXACT),
        ]
        expr = host_filter_expr(props, team=self.team)
        rendered = str(expr)
        assert "$browser" in rendered
        assert "$os" in rendered


def _overview(
    *,
    date_from: str = "-7d",
    date_to: str | None = None,
    properties: list | None = None,
    compare: bool = False,
) -> WebOverviewQuery:
    return WebOverviewQuery(
        dateRange=DateRange(date_from=date_from, date_to=date_to),
        properties=properties or [],
        compareFilter=CompareFilter(compare=compare) if compare else None,
    )


def _stats(
    *,
    date_from: str = "-7d",
    breakdown_by: WebStatsBreakdown = WebStatsBreakdown.BROWSER,
    properties: list | None = None,
) -> WebStatsTableQuery:
    return WebStatsTableQuery(
        dateRange=DateRange(date_from=date_from),
        breakdownBy=breakdown_by,
        properties=properties or [],
    )


class TestComputeFiltersEligibilityHash(SimpleTestCase):
    def test_stable_across_calls_with_identical_query(self) -> None:
        q = _overview()
        assert compute_filters_eligibility_hash(q, "UTC") == compute_filters_eligibility_hash(q, "UTC")

    def test_stable_across_freshly_built_equal_queries(self) -> None:
        assert compute_filters_eligibility_hash(_overview(), "UTC") == compute_filters_eligibility_hash(
            _overview(), "UTC"
        )

    def test_date_range_fragments_key(self) -> None:
        a = compute_filters_eligibility_hash(_overview(date_from="-7d"), "UTC")
        b = compute_filters_eligibility_hash(_overview(date_from="-30d"), "UTC")
        assert a != b

    def test_breakdown_fragments_key(self) -> None:
        a = compute_filters_eligibility_hash(_stats(breakdown_by=WebStatsBreakdown.BROWSER), "UTC")
        b = compute_filters_eligibility_hash(_stats(breakdown_by=WebStatsBreakdown.OS), "UTC")
        assert a != b

    def test_filter_value_fragments_key(self) -> None:
        chrome = [EventPropertyFilter(key="$browser", value="Chrome", operator=PropertyOperator.EXACT)]
        firefox = [EventPropertyFilter(key="$browser", value="Firefox", operator=PropertyOperator.EXACT)]
        assert compute_filters_eligibility_hash(
            _overview(properties=chrome), "UTC"
        ) != compute_filters_eligibility_hash(_overview(properties=firefox), "UTC")

    def test_filter_operator_fragments_key(self) -> None:
        exact = [EventPropertyFilter(key="$browser", value="Chrome", operator=PropertyOperator.EXACT)]
        is_not = [EventPropertyFilter(key="$browser", value="Chrome", operator=PropertyOperator.IS_NOT)]
        assert compute_filters_eligibility_hash(_overview(properties=exact), "UTC") != compute_filters_eligibility_hash(
            _overview(properties=is_not), "UTC"
        )

    def test_query_kind_fragments_key(self) -> None:
        assert compute_filters_eligibility_hash(_overview(), "UTC") != compute_filters_eligibility_hash(_stats(), "UTC")

    def test_timezone_fragments_key(self) -> None:
        q = _overview()
        assert compute_filters_eligibility_hash(q, "UTC") != compute_filters_eligibility_hash(q, "America/New_York")

    def test_compare_filter_fragments_key(self) -> None:
        assert compute_filters_eligibility_hash(_overview(compare=False), "UTC") != compute_filters_eligibility_hash(
            _overview(compare=True), "UTC"
        )

    def test_property_order_currently_fragments_key_documented_not_desired(self) -> None:
        a = [
            EventPropertyFilter(key="$browser", value="Chrome", operator=PropertyOperator.EXACT),
            EventPropertyFilter(key="$os", value="Mac OS X", operator=PropertyOperator.EXACT),
        ]
        b = list(reversed(a))
        # NOTE: we don't currently canonicalize order. If two clients send the
        # same filter set in different orders they will hash to different keys.
        # Document the current behavior rather than the desired one — change
        # this assertion if we add canonical ordering upstream.
        assert compute_filters_eligibility_hash(_overview(properties=a), "UTC") != compute_filters_eligibility_hash(
            _overview(properties=b), "UTC"
        )

    def test_use_web_analytics_precompute_toggle_does_not_fragment_key(self) -> None:
        q_on = WebOverviewQuery(
            dateRange=DateRange(date_from="-7d"),
            properties=[],
            useWebAnalyticsPrecompute=True,
        )
        q_off = WebOverviewQuery(
            dateRange=DateRange(date_from="-7d"),
            properties=[],
            useWebAnalyticsPrecompute=False,
        )
        assert compute_filters_eligibility_hash(q_on, "UTC") == compute_filters_eligibility_hash(q_off, "UTC")

    def test_hash_is_64_char_hex(self) -> None:
        h = compute_filters_eligibility_hash(_overview(), "UTC")
        assert len(h) == 64
        int(h, 16)


class TestComputeShapeCapKey(SimpleTestCase):
    def test_date_range_variants_share_one_slot(self) -> None:
        # Buckets are reused across requested ranges (the namespace sentinelizes time
        # windows), so date-range variants of one shape must map to one cap key —
        # otherwise a user could exhaust the ceiling by replaying different timestamps.
        a = compute_shape_cap_key(_overview(date_from="-7d"), "UTC")
        b = compute_shape_cap_key(_overview(date_from="-30d"), "UTC")
        assert a == b

    def test_compare_filter_does_not_fragment(self) -> None:
        # A compare query's current and previous period share the same namespace.
        assert compute_shape_cap_key(_overview(compare=True), "UTC") == compute_shape_cap_key(_overview(), "UTC")

    def test_test_account_filters_fragment_the_slot(self) -> None:
        # Test-account filters resolve from team config into the INSERT namespace but not
        # the query payload, so changing them must mint a distinct slot — otherwise an admin
        # could alias many namespaces onto one slot by editing the filters (veria review).
        taf_a = [EventPropertyFilter(key="email", value="@acme.com", operator=PropertyOperator.NOT_ICONTAINS)]
        taf_b = [EventPropertyFilter(key="email", value="@test.com", operator=PropertyOperator.NOT_ICONTAINS)]
        assert compute_shape_cap_key(_overview(), "UTC", taf_a) != compute_shape_cap_key(_overview(), "UTC", taf_b)
        # No filters is the same as an empty list.
        assert compute_shape_cap_key(_overview(), "UTC", None) == compute_shape_cap_key(_overview(), "UTC", [])

    def test_filters_and_breakdown_still_fragment(self) -> None:
        # Genuinely distinct namespaces must still occupy distinct slots.
        base = compute_shape_cap_key(_stats(breakdown_by=WebStatsBreakdown.BROWSER), "UTC")
        other_breakdown = compute_shape_cap_key(_stats(breakdown_by=WebStatsBreakdown.DEVICE_TYPE), "UTC")
        filtered = compute_shape_cap_key(
            _stats(
                breakdown_by=WebStatsBreakdown.BROWSER,
                properties=[EventPropertyFilter(key="$host", value="a.com", operator=PropertyOperator.EXACT)],
            ),
            "UTC",
        )
        assert base != other_breakdown
        assert base != filtered


class TestFiltersEligibilityHashContextvarBinding(ClickhouseTestMixin, APIBaseTest):
    """Verifies that `WebAnalyticsQueryRunner.calculate()` binds `filters_eligibility_hash`
    on `structlog.contextvars` so every log emitted inside the request —
    including from code called via `super().calculate()` and downstream paths
    like the lazy framework's `lazy_computation.executed` — picks it up via
    the project-wide `merge_contextvars` processor.

    The tests inspect `structlog.contextvars.get_contextvars()` directly rather
    than going through `structlog.testing.capture_logs()` because the latter
    replaces the configured processor chain and therefore doesn't run
    `merge_contextvars` — capture_logs would falsely report the field missing
    even when production code is correct."""

    def _runner(self) -> WebOverviewQueryRunner:
        return WebOverviewQueryRunner(
            team=self.team,
            query=WebOverviewQuery(
                dateRange=DateRange(date_from="-7d"),
                properties=[],
            ),
        )

    def test_filters_eligibility_hash_bound_during_super_calculate(self) -> None:
        """While `super().calculate()` is running, `get_contextvars()` should
        return `filters_eligibility_hash` — this is the property the `merge_contextvars`
        processor relies on to attach the field to every log inside the call
        tree (`lazy_computation.executed`, eligibility-rejected lines, etc.).

        Patches `AnalyticsQueryRunner.calculate` (the parent reached by
        `super().calculate()`), NOT a runner-level class — patching at the
        binding class would replace the very method that wraps the
        contextvar block."""
        runner = self._runner()
        expected = runner.filters_eligibility_hash
        assert expected is not None

        captured: dict = {}
        original = AnalyticsQueryRunner.calculate

        def spy(self_):
            captured.update(get_contextvars())
            return original(self_)

        with mock.patch.object(AnalyticsQueryRunner, "calculate", spy):
            runner.calculate()

        assert captured.get("filters_eligibility_hash") == expected

    def test_filters_eligibility_hash_unbound_after_calculate_returns(self) -> None:
        """The contextvar must not leak past `calculate()` — `get_contextvars()`
        outside the request should NOT include the prior request's hash."""
        runner = self._runner()
        runner.calculate()
        assert "filters_eligibility_hash" not in get_contextvars()

    def test_filters_eligibility_hash_unbound_after_calculate_raises(self) -> None:
        """Same cleanup invariant when `calculate()` raises — the contextvar
        must still be unbound (otherwise an exception in one request would
        leak its filters_eligibility_hash into the next request on the same worker)."""
        runner = self._runner()

        with mock.patch.object(AnalyticsQueryRunner, "calculate", side_effect=RuntimeError("boom")):
            try:
                runner.calculate()
            except RuntimeError:
                pass

        assert "filters_eligibility_hash" not in get_contextvars()

    def test_filters_eligibility_hash_not_in_query_tags(self) -> None:
        """The hash is deliberately kept out of `tag_queries` — `system.query_log`
        has sub-day retention on prod, so a hash for multi-day analysis only
        makes sense on a long-retention source (Loki). This test pins the
        decision: if someone reintroduces it to the tags, they must intend it
        and update this assertion."""
        runner = self._runner()
        original = AnalyticsQueryRunner.calculate

        captured: dict = {}

        def spy(self_):
            captured["query_tag"] = get_query_tag_value("filters_eligibility_hash")
            return original(self_)

        with mock.patch.object(AnalyticsQueryRunner, "calculate", spy):
            runner.calculate()

        assert captured["query_tag"] is None


class TestTeamOomPin(BaseTest):
    def tearDown(self):
        redis.get_client().delete(_oom_pin_key(self.team.pk))
        super().tearDown()

    def test_unpinned_team(self):
        assert is_team_oom_pinned(self.team.pk) is False

    def test_pin_then_read_with_ttl(self):
        pin_team_oom(self.team.pk)
        assert is_team_oom_pinned(self.team.pk) is True
        ttl = redis.get_client().ttl(_oom_pin_key(self.team.pk))
        assert 0 < ttl <= OOM_PIN_TTL_SECONDS

    @mock.patch(f"{_COMMON}.redis.get_client", side_effect=Exception("redis down"))
    def test_redis_failure_reads_as_unpinned(self, _client):
        assert is_team_oom_pinned(self.team.pk) is False


class TestWebEnsurePrecomputed(BaseTest):
    @parameterized.expand(
        [
            ("off", False, None),
            ("on", True, "webAnalyticsEagerBaselineWarming"),
            ("revalidation", True, REVALIDATION_TRIGGER),
        ]
    )
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_classification_context_matches_insert_modifiers(
        self, _name: str, enabled: bool, trigger: str | None, mock_ensure: mock.Mock
    ) -> None:
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[])
        runner = WebOverviewQueryRunner(
            team=self.team,
            query=_overview(),
            modifiers=HogQLQueryModifiers(cookielessTrafficIsRegular=enabled),
        )
        insert_modifiers = HogQLQueryModifiers(cookielessTrafficIsRegular=not enabled, sessionIdPushdown=True)
        with tags_context(trigger=trigger):
            web_ensure_precomputed(team=self.team, runner=runner, modifiers=insert_modifiers)
        kwargs = mock_ensure.call_args.kwargs
        assert kwargs["modifiers"].cookielessTrafficIsRegular is enabled
        assert kwargs["modifiers"].sessionIdPushdown is True
        assert insert_modifiers.cookielessTrafficIsRegular is not enabled
        assert kwargs.get("cache_key_context") == (
            {"traffic_classification": "cookieless-missing-ua-v1"} if enabled else None
        )

    @parameterized.expand(
        [
            ("no_bot_filter", [], {"traffic_classification": "cookieless-missing-ua-v1"}),
            (
                "bot_filter",
                [EventPropertyFilter(key="$virt_is_bot", operator=PropertyOperator.EXACT, value=["false"])],
                {"traffic_classification": "cookieless-missing-ua-v1+sdk-missing-ua-v1"},
            ),
        ]
    )
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_only_queries_that_classify_traffic_get_a_new_hash(
        self, _name: str, properties: list, expected: dict, mock_ensure: mock.Mock
    ) -> None:
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[])
        runner = WebOverviewQueryRunner(
            team=self.team,
            query=_overview(properties=properties),
            modifiers=HogQLQueryModifiers(cookielessTrafficIsRegular=True),
        )
        ensure_web_overview_precomputed(runner, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 8, tzinfo=UTC))
        assert mock_ensure.call_args.kwargs["cache_key_context"] == expected

    @parameterized.expand(
        [
            ("v3", SessionTableVersion.V3, {"sessions_table": "v3"}),
            ("v2", SessionTableVersion.V2, None),
            ("auto", SessionTableVersion.AUTO, None),
        ]
    )
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_a_bucket_reads_the_runners_sessions_table_and_v3_buckets_are_keyed_apart(
        self, _name: str, version: SessionTableVersion, expected_context: dict | None, mock_ensure: mock.Mock
    ) -> None:
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[])
        runner = WebOverviewQueryRunner(
            team=self.team, query=_overview(), modifiers=HogQLQueryModifiers(sessionTableVersion=version)
        )

        ensure_web_overview_precomputed(runner, datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 8, tzinfo=UTC))

        assert mock_ensure.call_args.kwargs["modifiers"].sessionTableVersion == version
        assert mock_ensure.call_args.kwargs.get("cache_key_context") == expected_context

    @parameterized.expand(
        [
            ("inside_the_coverage", datetime(2026, 11, 1, tzinfo=UTC), SessionTableVersion.V3),
            ("before_the_coverage", datetime(2026, 9, 1, tzinfo=UTC), SessionTableVersion.AUTO),
        ]
    )
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_a_build_without_a_runner_resolves_the_sessions_table_from_its_start(
        self, _name: str, time_range_start: datetime, expected: SessionTableVersion, mock_ensure: mock.Mock
    ) -> None:
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[])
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
            web_ensure_precomputed(
                team=self.team, ttl_seconds={"default": 3600}, table=None, time_range_start=time_range_start
            )

        assert mock_ensure.call_args.kwargs["modifiers"].sessionTableVersion == expected

    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_test_account_cohort_that_classifies_traffic_gets_a_new_hash(self, mock_ensure: mock.Mock) -> None:
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[])
        bot_leaf = {
            "type": "behavioral",
            "key": "$pageview",
            "event_type": "events",
            "value": "performed_event",
            "event_filters": [{"key": "$virt_is_bot", "type": "event", "value": ["true"], "operator": "exact"}],
        }
        cohort = Cohort.objects.create(
            team=self.team, name="bots", filters={"properties": {"type": "AND", "values": [bot_leaf]}}
        )
        self.team.test_account_filters = [{"key": "id", "type": "cohort", "value": cohort.pk, "operator": "not_in"}]
        self.team.save()
        runner = WebOverviewQueryRunner(
            team=self.team,
            query=_overview().model_copy(update={"filterTestAccounts": True}),
            modifiers=HogQLQueryModifiers(cookielessTrafficIsRegular=True),
        )
        ensure_web_overview_precomputed(runner, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 8, tzinfo=UTC))
        assert mock_ensure.call_args.kwargs["cache_key_context"] == {
            "traffic_classification": "cookieless-missing-ua-v1+sdk-missing-ua-v1"
        }

    def tearDown(self):
        redis.get_client().delete(_oom_pin_key(self.team.pk))
        super().tearDown()

    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_pins_team_on_oom_and_runs_uncapped_first(self, mock_ensure):
        mock_ensure.return_value = LazyComputationResult(ready=False, job_ids=[], memory_exceeded=True)
        web_ensure_precomputed(team=self.team, ttl_seconds={"default": 3600}, table=None)
        # ran width-uncapped this time (not yet pinned), then pinned for next time; the
        # schedule is normalized to a TtlSchedule carrying the session-pad finality lag
        passed = mock_ensure.call_args.kwargs["ttl_seconds"]
        assert isinstance(passed, TtlSchedule)
        assert passed.default_ttl_seconds == 3600
        assert passed.max_window_days is None
        assert passed.settling_period_seconds == SESSION_SETTLING_SECONDS
        assert is_team_oom_pinned(self.team.pk) is True

    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_pinned_team_gets_width_capped_schedule(self, mock_ensure):
        pin_team_oom(self.team.pk)
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[], memory_exceeded=False)
        web_ensure_precomputed(team=self.team, ttl_seconds={"default": 3600}, table=None)
        passed = mock_ensure.call_args.kwargs["ttl_seconds"]
        assert isinstance(passed, TtlSchedule)
        assert passed.max_window_days == 1

    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_already_pinned_oom_refreshes_ttl(self, mock_ensure):
        pin_team_oom(self.team.pk)
        # expire-soon, then a re-OOM should refresh the TTL back to full
        redis.get_client().expire(_oom_pin_key(self.team.pk), 5)
        mock_ensure.return_value = LazyComputationResult(ready=False, job_ids=[], memory_exceeded=True)
        web_ensure_precomputed(team=self.team, ttl_seconds={"default": 3600}, table=None)
        ttl = redis.get_client().ttl(_oom_pin_key(self.team.pk))
        assert ttl > 5

    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_no_pin_on_success(self, mock_ensure):
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[], memory_exceeded=False)
        web_ensure_precomputed(team=self.team, ttl_seconds={"default": 3600}, table=None)
        assert is_team_oom_pinned(self.team.pk) is False

    @parameterized.expand(
        [
            ("defaults_to_no_quorum", {}, False),
            ("explicit_override_survives", {"read_after_write": True}, True),
        ]
    )
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_builds_never_require_replica_quorum(self, _name, extra_kwargs, expected, mock_ensure):
        # No web analytics build is read back in-request, so the wrapper must opt out of
        # the framework's quorum wait: with it, one downed aux replica fails every build
        # (TOO_FEW_LIVE_REPLICAS) and precompute serving collapses region-wide. An
        # explicit caller override must survive — the default is a setdefault, not a stamp.
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[], memory_exceeded=False)
        web_ensure_precomputed(team=self.team, ttl_seconds={"default": 3600}, table=None, **extra_kwargs)
        assert mock_ensure.call_args.kwargs["read_after_write"] is expected

    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_pinned_team_restamps_prebuilt_schedule(self, mock_ensure):
        # A caller may pass an already-built TtlSchedule (ensure_precomputed accepts one);
        # the pin must stamp the cap onto it, not crash by re-parsing it.
        pin_team_oom(self.team.pk)
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[], memory_exceeded=False)
        prebuilt = TtlSchedule(rules=[], default_ttl_seconds=3600, max_window_days=None)
        web_ensure_precomputed(team=self.team, ttl_seconds=prebuilt, table=None)
        passed = mock_ensure.call_args.kwargs["ttl_seconds"]
        assert isinstance(passed, TtlSchedule)
        assert passed.max_window_days == 1
        assert passed.default_ttl_seconds == 3600

    @parameterized.expand(
        [
            ("user_request", None),
            ("eager_warmer", {"trigger": "webAnalyticsEagerBaselineWarming"}),
            ("replay_warmer", {"trigger": "webAnalyticsQueryWarming"}),
            # The revalidation task itself must never get the grace — a re-run that can
            # be served stale would never refresh anything and freeze the cache.
            ("stale_revalidation", {"trigger": REVALIDATION_TRIGGER}),
            # The generic insight cache warmer isn't in the named trigger set — the
            # CACHE_WARMUP feature gate must classify it as background, or it would
            # persist stale rows into the insight cache under a fresh timestamp.
            ("insight_warmer", {"trigger": "warmingV2", "feature": Feature.CACHE_WARMUP}),
            # The lazy modules re-stamp feature=QUERY before ensuring, clobbering the
            # warmer's CACHE_WARMUP tag — the trigger alone must classify as background.
            ("insight_warmer_feature_clobbered", {"trigger": "warmingV2", "feature": Feature.QUERY}),
            ("unknown_future_warmer", {"feature": Feature.CACHE_WARMUP}),
        ]
    )
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_stale_while_revalidate_grace_by_trigger(self, _name, tags, mock_ensure):
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[])
        reset_query_tags()
        # Sentinel override proves the grace flows from the setting, not a hardcoded value.
        with override_settings(WEB_ANALYTICS_PRECOMPUTE_STALE_GRACE_SECONDS=1234):
            if tags is not None:
                with tags_context(**tags):
                    web_ensure_precomputed(team=self.team, ttl_seconds={"default": 3600}, table=None)
            else:
                web_ensure_precomputed(team=self.team, ttl_seconds={"default": 3600}, table=None)
        grace = mock_ensure.call_args.kwargs["stale_while_revalidate_seconds"]
        if tags is None:
            assert grace == 1234
        else:
            assert grace is None, f"background context {tags} must not be served stale"

    @parameterized.expand(
        [
            # A user-initiated force refresh (the "Reload" button -> force_blocking for
            # non-insight web tiles) must bypass the grace so it recomputes fresh instead
            # of being handed the very stale row it is trying to clear (the reported bug).
            ("force_blocking", ExecutionMode.CALCULATE_BLOCKING_ALWAYS.value, None),
            ("force_async", ExecutionMode.CALCULATE_ASYNC_ALWAYS.value, None),
            # A normal (non-forced) read must keep the grace, or every read pays a
            # synchronous recompute and the serve-stale optimization is lost.
            ("blocking", ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE.value, 1234),
        ]
    )
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_forced_refresh_bypasses_stale_grace(self, _name, execution_mode, expected_grace, mock_ensure):
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[])
        reset_query_tags()
        with override_settings(WEB_ANALYTICS_PRECOMPUTE_STALE_GRACE_SECONDS=1234):
            with tags_context(execution_mode=execution_mode):
                web_ensure_precomputed(team=self.team, ttl_seconds={"default": 3600}, table=None)
        assert mock_ensure.call_args.kwargs["stale_while_revalidate_seconds"] == expected_grace

    @parameterized.expand(
        [
            # A fresh-enough current-day bucket is still hours coarse (today band
            # is 4h), which an hourly graph renders as missing recent data. On a
            # forced refresh the current day must read as expired so the request
            # falls through to the live query instead of the coarse bucket.
            ("forced", ExecutionMode.CALCULATE_BLOCKING_ALWAYS.value, None, True),
            # The SWR revalidation task also runs under the forced execution mode,
            # and on background triggers the schedule sets the insert TTL too. The
            # override must not apply there, or the rebuilt current-day bucket
            # persists with a 1-second expiry that every ambient read misses.
            ("forced_background", ExecutionMode.CALCULATE_BLOCKING_ALWAYS.value, REVALIDATION_TRIGGER, False),
            ("not_forced", ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE.value, None, False),
        ]
    )
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_forced_refresh_expires_current_day_band(
        self, _name, execution_mode, trigger, expect_override, mock_ensure
    ):
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[])
        reset_query_tags()
        tags = {"execution_mode": execution_mode}
        if trigger is not None:
            tags["trigger"] = trigger
        with tags_context(**tags):
            web_ensure_precomputed(team=self.team, ttl_seconds={"0d": 4 * 3600, "default": 3600}, table=None)
        schedule = mock_ensure.call_args.kwargs["ttl_seconds"]
        first_cutoff, first_ttl = schedule.rules[0]
        if expect_override:
            assert first_ttl == 1
            assert first_cutoff.hour == 0 and first_cutoff.minute == 0
            assert schedule.get_ttl(django_timezone.now()) == 1
        else:
            assert first_ttl == 4 * 3600
            assert schedule.get_ttl(django_timezone.now()) == 4 * 3600

    @parameterized.expand(
        [
            # Jobs split on UTC day boundaries. For a team behind UTC the
            # current-day window starts before local midnight, and for a team
            # ahead of UTC the local morning lives in the previous UTC window;
            # a cutoff at local midnight itself misses those windows and Reload
            # keeps serving the coarse bucket.
            (
                "behind_utc",
                "America/Sao_Paulo",
                [datetime(2026, 8, 20, tzinfo=UTC)],
                datetime(2026, 8, 19, tzinfo=UTC),
            ),
            (
                "ahead_of_utc",
                "Asia/Tokyo",
                [datetime(2026, 8, 19, tzinfo=UTC), datetime(2026, 8, 20, tzinfo=UTC)],
                datetime(2026, 8, 18, tzinfo=UTC),
            ),
        ]
    )
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_forced_cutoff_expires_utc_windows_overlapping_local_day(
        self, _name, tz, expired_window_starts, fresh_window_start, mock_ensure
    ):
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[])
        reset_query_tags()
        self.team.timezone = tz
        with (
            time_machine.travel("2026-08-20T12:00:00Z", tick=False),
            tags_context(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS.value),
        ):
            web_ensure_precomputed(team=self.team, ttl_seconds={"0d": 4 * 3600, "default": 3600}, table=None)
        schedule = mock_ensure.call_args.kwargs["ttl_seconds"]
        for window_start in expired_window_starts:
            assert schedule.get_ttl(window_start) == 1
        assert schedule.get_ttl(fresh_window_start) == 3600


class TestStickyWarmShapes(BaseTest):
    def setUp(self):
        super().setUp()
        redis.get_client().delete(STICKY_WARM_SHAPES_KEY, _sticky_team_count_key(self.team.id))

    def tearDown(self):
        redis.get_client().delete(STICKY_WARM_SHAPES_KEY, _sticky_team_count_key(self.team.id))
        super().tearDown()

    def _runner(self, query=None):
        runner = mock.Mock()
        runner.team = self.team
        runner.query = query or _overview()
        runner._test_account_filters = []
        return runner

    def test_single_miss_leaves_only_a_marker(self):
        # A one-off exploration (a filter combo tried once) must never be
        # warmed — the whole point of the two-touch bar. First miss = marker,
        # invisible to the warmer.
        record_sticky_warm_shape(team=self.team, runner=self._runner())
        assert get_sticky_warm_shapes() == []
        assert redis.get_client().hlen(STICKY_WARM_SHAPES_KEY) == 1  # the marker

    def test_second_miss_upgrades_and_date_variants_share_one_entry(self):
        # Date-range variants share one bucket namespace, so their misses must
        # count as touches of ONE entry — otherwise the warmer replays the same
        # namespace once per variant. Two variant misses = two touches = sticky.
        record_sticky_warm_shape(team=self.team, runner=self._runner(_overview(date_from="-7d")))
        record_sticky_warm_shape(team=self.team, runner=self._runner(_overview(date_from="-30d")))
        # A different shape (filters) touched once stays a marker.
        filtered = _overview(properties=[EventPropertyFilter(key="$host", value="a.com", operator="exact")])
        record_sticky_warm_shape(team=self.team, runner=self._runner(filtered))

        entries = get_sticky_warm_shapes()
        assert len(entries) == 1
        assert entries[0]["team_id"] == self.team.id
        assert entries[0]["query"]["kind"] == "WebOverviewQuery"
        # A third miss of the sticky shape is a no-op, not a rewrite.
        record_sticky_warm_shape(team=self.team, runner=self._runner(_overview(date_from="-7d")))
        assert len(get_sticky_warm_shapes()) == 1

    def test_oversized_query_stays_a_marker(self):
        # A multi-megabyte filter value must not be retained in shared Redis for the
        # entry's lifetime. The second miss would upgrade the marker to a full entry,
        # but the oversized payload keeps it a marker instead.
        huge = _overview(properties=[EventPropertyFilter(key="$host", value="x" * 60_000, operator="exact")])
        record_sticky_warm_shape(team=self.team, runner=self._runner(huge))
        record_sticky_warm_shape(team=self.team, runner=self._runner(huge))
        assert get_sticky_warm_shapes() == []
        assert redis.get_client().hlen(STICKY_WARM_SHAPES_KEY) == 1  # marker only, never upgraded

    @mock.patch(f"{_COMMON}.STICKY_SHAPE_MAX_PER_TEAM", 1)
    def test_per_team_cap_refuses_new_shapes_but_still_upgrades_own_marker(self):
        # One tenant must not fill the shared hash and starve others: past its
        # per-team cap, new distinct shapes are refused even though the global
        # hash is nowhere near full. Upgrading the team's own existing marker
        # adds no field, so it must still proceed.
        record_sticky_warm_shape(team=self.team, runner=self._runner())  # shape A: marker, team count -> 1
        filtered = _overview(properties=[EventPropertyFilter(key="$host", value="a.com", operator="exact")])
        record_sticky_warm_shape(team=self.team, runner=self._runner(filtered))  # shape B: refused, team cap
        assert redis.get_client().hlen(STICKY_WARM_SHAPES_KEY) == 1
        record_sticky_warm_shape(team=self.team, runner=self._runner())  # shape A again: upgrades, not blocked
        assert len(get_sticky_warm_shapes()) == 1

    @mock.patch(f"{_COMMON}.STICKY_SHAPE_MAX_ENTRIES", 1)
    def test_full_set_refuses_new_shapes_but_upgrades_existing_markers(self):
        record_sticky_warm_shape(team=self.team, runner=self._runner())  # marker fills the cap
        filtered = _overview(properties=[EventPropertyFilter(key="$host", value="a.com", operator="exact")])
        record_sticky_warm_shape(team=self.team, runner=self._runner(filtered))  # refused: cap
        assert redis.get_client().hlen(STICKY_WARM_SHAPES_KEY) == 1
        # Upgrading the capped shape's own marker adds no field, so it proceeds.
        record_sticky_warm_shape(team=self.team, runner=self._runner())
        assert len(get_sticky_warm_shapes()) == 1

    def test_read_prunes_aged_and_undecodable_entries(self):
        record_sticky_warm_shape(team=self.team, runner=self._runner())
        record_sticky_warm_shape(team=self.team, runner=self._runner())  # upgrade to full
        client = redis.get_client()
        aged = time.time() - 48 * 3600
        client.hset(
            STICKY_WARM_SHAPES_KEY, "9999:aged", json.dumps({"team_id": 9999, "recorded_at": aged, "query": {}})
        )
        client.hset(STICKY_WARM_SHAPES_KEY, "9999:oldmark", json.dumps({"team_id": 9999, "recorded_at": aged}))
        client.hset(STICKY_WARM_SHAPES_KEY, "9999:garbage", "not json")
        # Fresh but malformed full entries: decodable JSON whose team_id is
        # missing or non-numeric must be pruned, never handed to the warmer —
        # one corrupt field would otherwise fail the whole hourly warm op.
        client.hset(
            STICKY_WARM_SHAPES_KEY, "9999:noteam", json.dumps({"recorded_at": time.time(), "query": {"kind": "x"}})
        )
        client.hset(
            STICKY_WARM_SHAPES_KEY,
            "9999:badteam",
            json.dumps({"team_id": "not-a-number", "recorded_at": time.time(), "query": {"kind": "x"}}),
        )

        entries = get_sticky_warm_shapes()
        assert len(entries) == 1
        assert entries[0]["team_id"] == self.team.id
        # Aged entries, aged markers, garbage, and malformed entries are pruned
        # from Redis too, not just filtered from the return value.
        assert client.hlen(STICKY_WARM_SHAPES_KEY) == 1


class TestVolumeFloor(BaseTest):
    def setUp(self):
        super().setUp()
        _VOLUME_FLOOR_LOCAL_CACHE.clear()

    def tearDown(self):
        client = redis.get_client()
        client.delete(VOLUME_FLOOR_TEAMS_KEY, VOLUME_FLOOR_READY_KEY, f"{VOLUME_FLOOR_TEAMS_KEY}:staging")
        _VOLUME_FLOOR_LOCAL_CACHE.clear()
        super().tearDown()

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS=100_000)
    def test_fail_open_until_published_then_enforces_membership(self):
        assert is_team_above_volume_floor(self.team.pk) is True  # unpublished: fail open
        _VOLUME_FLOOR_LOCAL_CACHE.clear()

        publish_volume_floor_teams([self.team.pk + 1])
        assert is_team_above_volume_floor(self.team.pk) is False
        assert is_team_above_volume_floor(self.team.pk + 1) is True
        _VOLUME_FLOOR_LOCAL_CACHE.clear()

        # Republish replaces the whole set: the previous member drops out.
        publish_volume_floor_teams([self.team.pk])
        assert is_team_above_volume_floor(self.team.pk) is True
        assert is_team_above_volume_floor(self.team.pk + 1) is False

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS=100_000)
    def test_hysteresis_keeps_existing_members_above_exit_floor(self):
        member = self.team.pk + 1
        newcomer = self.team.pk + 2
        publish_volume_floor_teams([member])
        # Next pass: member fell under the entry floor but stays above the exit
        # floor; newcomer is between the floors and was never a member.
        publish_volume_floor_teams([], above_exit_floor=[member, newcomer])
        assert is_team_above_volume_floor(member) is True
        assert is_team_above_volume_floor(newcomer) is False

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS=100_000)
    def test_env_enrolled_teams_bypass_the_floor(self):
        publish_volume_floor_teams([self.team.pk + 1])
        with override_settings(WEB_ANALYTICS_LAZY_PRECOMPUTE_TEAM_IDS=[self.team.pk]):
            assert is_team_above_volume_floor(self.team.pk) is True

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS=100_000)
    def test_empty_publish_enforces_below_floor_for_everyone(self):
        publish_volume_floor_teams([self.team.pk])
        _VOLUME_FLOOR_LOCAL_CACHE.clear()
        # No team above the floor is a valid verdict, not an error: the set is
        # dropped, the sentinel stays, and every non-enrolled team reads below
        # floor instead of the publish raising mid-pipeline.
        publish_volume_floor_teams([])
        assert is_team_above_volume_floor(self.team.pk) is False

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS=100_000)
    def test_lost_teams_set_fails_open_despite_sentinel(self):
        publish_volume_floor_teams([self.team.pk + 1])
        _VOLUME_FLOOR_LOCAL_CACHE.clear()
        # Eviction or TTL drift can lose the set while the sentinel survives;
        # that must read as "state lost, fail open", not fleet-wide below-floor.
        redis.get_client().delete(VOLUME_FLOOR_TEAMS_KEY)
        assert is_team_above_volume_floor(self.team.pk) is True

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS=0)
    def test_zero_floor_disables_the_check(self):
        publish_volume_floor_teams([self.team.pk + 1])
        assert is_team_above_volume_floor(self.team.pk) is True

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS=100_000)
    def test_gate_rejects_below_floor_team_including_background(self):
        publish_volume_floor_teams([self.team.pk + 1])
        runner = WebOverviewQueryRunner(
            query=WebOverviewQuery(dateRange=DateRange(date_from="-7d"), properties=[]), team=self.team
        )
        with mock.patch(
            "products.web_analytics.backend.hogql_queries.web_lazy_precompute_common.posthoganalytics.feature_enabled",
            return_value=True,
        ):
            with self.assertRaises(BelowVolumeFloor):
                check_common_eligibility(
                    team=self.team,
                    use_web_analytics_precompute=None,
                    conversion_goal=None,
                    sampling=None,
                    modifiers=runner.modifiers,
                    properties=[],
                    resolve_date_range=lambda: (None, None),
                )
            # The floor must hold for warming replays too — building buckets
            # for a below-floor team is the waste the floor exists to stop.
            with tags_context(trigger="webAnalyticsStaleRevalidation", feature=Feature.CACHE_WARMUP):
                with self.assertRaises(BelowVolumeFloor):
                    check_common_eligibility(
                        team=self.team,
                        use_web_analytics_precompute=None,
                        conversion_goal=None,
                        sampling=None,
                        modifiers=runner.modifiers,
                        properties=[],
                        resolve_date_range=lambda: (None, None),
                    )

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS=100_000)
    def test_overview_stats_trends_gate_rejects_below_floor_team(self):
        # Overview, stats, and trends reach the gate through `can_use_lazy_precompute`
        # / `check_common_eligible`, not `check_common_eligibility`. Without the floor
        # check there, a below-floor team keeps serving those primary tiles from
        # precompute. The flag is forced on so the floor is the only rejection reason.
        publish_volume_floor_teams([self.team.pk + 1])
        runner = WebOverviewQueryRunner(
            query=WebOverviewQuery(dateRange=DateRange(date_from="-7d"), properties=[]), team=self.team
        )
        with mock.patch(
            "products.web_analytics.backend.hogql_queries.web_analytics_lazy_precompute.is_precompute_enabled_for_team",
            return_value=True,
        ):
            assert can_use_lazy_precompute(runner, log_prefix="web_overview") is False


class TestRevalidationEventsTable(SimpleTestCase):
    def setUp(self) -> None:
        TEST_clear_clients()
        self.addCleanup(TEST_clear_clients)

    def test_rebuilds_keep_the_events_table_and_debounce_each_table_separately(self) -> None:
        team = Team(id=44, timezone="UTC")
        query = WebOverviewQuery(dateRange=DateRange(date_from="-7d"), properties=[])
        with (
            mock.patch(
                "products.web_analytics.backend.tasks.lazy_precompute_revalidation"
                ".revalidate_web_analytics_precompute.apply_async"
            ) as enqueue,
            new_events_schema_for_request(),
        ):
            for native in (False, True, False, True):
                with events_route_scope(HogQLQueryModifiers(useNewEventsSchema=native)):
                    enqueue_stale_revalidation(team=team, query=query, family="web_overview")

        assert [
            call.kwargs["kwargs"]["query"]["modifiers"]["useNewEventsSchema"] for call in enqueue.call_args_list
        ] == [
            False,
            True,
        ]
        assert query.modifiers is None


class TestStaleRevalidationEnqueue(BaseTest):
    def setUp(self):
        super().setUp()
        self.query = WebOverviewQuery(dateRange=DateRange(date_from="-7d"), properties=[])

    def tearDown(self):
        reset_query_tags()
        # Debounce/budget keys persist in the shared test Redis; scrub so tests
        # stay order-independent.
        client = redis.get_client()
        keys = client.keys(f"web_swr_reval*{self.team.pk}*")
        if keys:
            client.delete(*keys)
        super().tearDown()

    def _delay_patch(self):
        return mock.patch(
            "products.web_analytics.backend.tasks.lazy_precompute_revalidation"
            ".revalidate_web_analytics_precompute.apply_async"
        )

    def test_handle_stale_served_tags_read_and_debounces_same_shape(self):
        # Repeated stale serves of the same shape (current + compare period, or a user
        # hammering forced refresh) must tag the read and mint exactly one revalidation
        # task within the debounce window.
        runner = WebOverviewQueryRunner(team=self.team, query=self.query)
        reset_query_tags()
        with self._delay_patch() as delay:
            for _ in range(3):
                handle_stale_served(runner=runner, family="web_overview")
        assert get_query_tag_value("precompute_stale") is True
        assert delay.call_count == 1
        # The warm gets a head start delay so it never contends with the
        # dashboard burst that enqueued it.
        assert delay.call_args.kwargs["countdown"] == REVALIDATION_START_DELAY_SECONDS
        # Expiry is measured from publication, so the head start must not eat
        # into the queue's pickup window.
        assert delay.call_args.kwargs["expires"] == REVALIDATION_START_DELAY_SECONDS + REVALIDATION_EXPIRES_SECONDS
        payload = delay.call_args.kwargs["kwargs"]
        assert payload["team_id"] == self.team.pk
        assert payload["query"]["kind"] == "WebOverviewQuery"

    def test_distinct_stale_shapes_each_get_a_revalidation(self):
        # The debounce is per (team, family, shape), not per request: a second stale
        # family in the same request context must still get its own refresh, or its
        # data stays stale until a warmer happens to cover it.
        overview_runner = WebOverviewQueryRunner(team=self.team, query=self.query)
        stats_query = WebStatsTableQuery(
            dateRange=DateRange(date_from="-7d"), properties=[], breakdownBy=WebStatsBreakdown.PAGE
        )
        stats_runner = WebStatsTableQueryRunner(team=self.team, query=stats_query)
        reset_query_tags()
        with self._delay_patch() as delay:
            handle_stale_served(runner=overview_runner, family="web_overview")
            handle_stale_served(runner=stats_runner, family="web_stats")
        assert delay.call_count == 2

    def test_channel_rule_variants_get_distinct_debounce_keys(self):
        # Channel-filtered shapes are distinct per custom-rules set (the rules join
        # the job hash), so one rule set's stale serve must not debounce-suppress
        # revalidating another's.
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="-7d"),
            properties=[SessionPropertyFilter(key="$channel_type", value="Direct", operator=PropertyOperator.EXACT)],
        )
        rules = [
            {
                "channel_type": "Partners",
                "combiner": "OR",
                "id": "r1",
                "items": [{"id": "c1", "key": "utm_source", "op": "exact", "value": ["partner"]}],
            }
        ]
        default_runner = WebOverviewQueryRunner(team=self.team, query=query)
        self.team.modifiers = {"customChannelTypeRules": rules}
        self.team.save()
        rules_runner = WebOverviewQueryRunner(team=self.team, query=query)
        with self._delay_patch() as delay:
            handle_stale_served(runner=default_runner, family="web_overview")
            handle_stale_served(runner=rules_runner, family="web_overview")
        assert delay.call_count == 2

    def test_per_team_budget_bounds_distinct_shape_enqueues(self):
        # Filters/dates are request-controlled, so distinct shapes are unbounded;
        # the per-team budget must cap total enqueues per window regardless.
        from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import (
            REVALIDATION_TEAM_BUDGET_PER_WINDOW,
        )

        with self._delay_patch() as delay:
            for i in range(REVALIDATION_TEAM_BUDGET_PER_WINDOW + 10):
                query = WebOverviewQuery(
                    dateRange=DateRange(date_from=f"2024-01-{(i % 27) + 1:02d}", date_to="2024-06-01"),
                    properties=[
                        EventPropertyFilter(key="$host", value=f"h{i}.example.com", operator=PropertyOperator.EXACT)
                    ],
                )
                runner = WebOverviewQueryRunner(team=self.team, query=query)
                handle_stale_served(runner=runner, family="web_overview")
        assert delay.call_count == REVALIDATION_TEAM_BUDGET_PER_WINDOW

        # A budget-rejected shape must not stay debounce-locked: once the budget
        # window clears, the SAME shape (i=30 above was rejected) gets its warm
        # on the next request — the rejection must release its debounce claim.
        redis.get_client().delete(f"web_swr_reval_budget:{self.team.pk}")
        rejected_query = WebOverviewQuery(
            dateRange=DateRange(date_from=f"2024-01-{(30 % 27) + 1:02d}", date_to="2024-06-01"),
            properties=[EventPropertyFilter(key="$host", value="h30.example.com", operator=PropertyOperator.EXACT)],
        )
        with self._delay_patch() as delay:
            handle_stale_served(
                runner=WebOverviewQueryRunner(team=self.team, query=rejected_query), family="web_overview"
            )
        assert delay.call_count == 1

    def test_broker_failure_does_not_break_the_stale_read_path(self):
        # handle_stale_served runs inside the families' read try/except before the stale
        # rows are read — a broker outage raising out of it would discard the stale
        # result and fall back to the expensive live query, inverting SWR's purpose.
        runner = WebOverviewQueryRunner(team=self.team, query=self.query)
        reset_query_tags()
        with self._delay_patch() as delay:
            delay.side_effect = Exception("broker down")
            handle_stale_served(runner=runner, family="web_overview")
        assert get_query_tag_value("precompute_stale") is True


class TestServeLiveWarmBehind(BaseTest):
    """User-facing ensures are check-only (never insert inline); a miss enqueues
    a background warm. Background warming triggers keep computing inline —
    without that split, either dashboards pay for their own backfill again
    (the inline self-DoS) or the warmers stop producing jobs entirely."""

    def _runner(self):
        runner = mock.Mock()
        runner.team = self.team
        runner.query = _overview()
        runner.modifiers = HogQLQueryModifiers()
        runner._test_account_filters = []
        return runner

    @mock.patch(f"{_COMMON}.record_sticky_warm_shape")
    @mock.patch(f"{_COMMON}.enqueue_stale_revalidation")
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_user_facing_is_check_only_and_warms_on_miss(self, mock_ensure, mock_enqueue, mock_sticky):
        mock_ensure.return_value = LazyComputationResult(ready=False, job_ids=[], memory_exceeded=False)
        runner = self._runner()
        web_ensure_precomputed(
            team=self.team, runner=runner, family="web_overview", ttl_seconds={"default": 3600}, table=None
        )
        assert mock_ensure.call_args.kwargs["run_inserts"] is False
        assert "runner" not in mock_ensure.call_args.kwargs
        assert "family" not in mock_ensure.call_args.kwargs
        mock_enqueue.assert_called_once_with(team=self.team, query=runner.query, family="web_overview")
        # The check-missed shape also becomes sticky, so the hourly warmer keeps
        # it warm instead of letting the one-off reactive build expire.
        mock_sticky.assert_called_once_with(team=self.team, runner=runner)

    @mock.patch(f"{_COMMON}.enqueue_stale_revalidation")
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_user_facing_hit_does_not_enqueue(self, mock_ensure, mock_enqueue):
        mock_ensure.return_value = LazyComputationResult(ready=True, job_ids=[], memory_exceeded=False)
        web_ensure_precomputed(
            team=self.team, runner=self._runner(), family="web_overview", ttl_seconds={"default": 3600}, table=None
        )
        mock_enqueue.assert_not_called()

    @parameterized.expand(
        [
            (
                "oldest_of_current_and_previous_in_utc",
                [
                    (True, datetime(2024, 1, 15, 11, 0, tzinfo=UTC)),
                    (True, datetime(2024, 1, 15, 11, 30, tzinfo=timezone(timedelta(hours=2)))),
                ],
                "2024-01-15T09:30:00+00:00",
            ),
            (
                "miss_does_not_count",
                [
                    (False, datetime(2024, 1, 15, 8, 0, tzinfo=UTC)),
                    (True, datetime(2024, 1, 15, 11, 0, tzinfo=UTC)),
                ],
                "2024-01-15T11:00:00+00:00",
            ),
            ("nothing_served", [(False, None)], None),
        ]
    )
    @mock.patch(f"{_COMMON}.record_sticky_warm_shape")
    @mock.patch(f"{_COMMON}.enqueue_stale_revalidation")
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_runner_reports_oldest_served_computed_at(
        self, _name, ensures, expected, mock_ensure, _mock_enqueue, _mock_sticky
    ):
        runner = WebOverviewQueryRunner(team=self.team, query=_overview())
        for ready, computed_at in ensures:
            mock_ensure.return_value = LazyComputationResult(ready=ready, job_ids=[], computed_at=computed_at)
            web_ensure_precomputed(
                team=self.team, runner=runner, family="web_overview", ttl_seconds={"default": 3600}, table=None
            )
        assert runner.lazy_precompute_computed_at_iso() == expected

    @mock.patch(f"{_COMMON}.enqueue_stale_revalidation")
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_background_warming_still_inserts_inline(self, mock_ensure, mock_enqueue):
        mock_ensure.return_value = LazyComputationResult(ready=False, job_ids=[], memory_exceeded=False)
        with tags_context(trigger="webAnalyticsEagerBaselineWarming"):
            web_ensure_precomputed(
                team=self.team, runner=self._runner(), family="web_overview", ttl_seconds={"default": 3600}, table=None
            )
        assert mock_ensure.call_args.kwargs["run_inserts"] is True
        # The warmer IS the refresh mechanism; a miss must not re-enqueue itself.
        mock_enqueue.assert_not_called()


class TestTryReservePrecomputeShape(BaseTest):
    def setUp(self):
        super().setUp()
        redis.get_client().delete(_team_shape_set_key(self.team.pk))

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MAX_SHAPES_PER_TEAM=2)
    def test_new_shapes_admitted_to_ceiling_then_only_known_ones(self):
        assert try_reserve_precompute_shape(self.team.pk, "a") is True
        assert try_reserve_precompute_shape(self.team.pk, "b") is True
        # At the ceiling a brand-new shape is dropped early so the team stops minting namespaces,
        assert try_reserve_precompute_shape(self.team.pk, "c") is False
        # but a shape it already holds keeps building — capping refreshes would freeze live shapes stale.
        assert try_reserve_precompute_shape(self.team.pk, "a") is True

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MAX_SHAPES_PER_TEAM=0)
    def test_zero_ceiling_disables_the_cap(self):
        for i in range(5):
            assert try_reserve_precompute_shape(self.team.pk, f"shape-{i}") is True

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MAX_SHAPES_PER_TEAM=10)
    def test_shape_set_gets_a_ttl_so_the_counter_self_heals(self):
        try_reserve_precompute_shape(self.team.pk, "a")
        ttl = redis.get_client().ttl(_team_shape_set_key(self.team.pk))
        assert 0 < ttl <= TEAM_SHAPE_SET_TTL_SECONDS

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MAX_SHAPES_PER_TEAM=1)
    @mock.patch(f"{_COMMON}.redis.get_client", side_effect=Exception("redis down"))
    def test_redis_failure_fails_open(self, _client):
        # A backstop must never block a legitimate build: a Redis blip has to admit the shape.
        assert try_reserve_precompute_shape(self.team.pk, "a") is True


class TestPrecomputeShapeCapWiring(BaseTest):
    def setUp(self):
        super().setUp()
        redis.get_client().delete(_team_shape_set_key(self.team.pk))

    def _runner(self):
        runner = mock.Mock()
        runner.team = self.team
        runner.query = _overview()
        runner.modifiers = HogQLQueryModifiers()
        runner._test_account_filters = []
        return runner

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MAX_SHAPES_PER_TEAM=1)
    @mock.patch(f"{_COMMON}.enqueue_stale_revalidation")
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_at_ceiling_new_shape_build_becomes_check_only(self, mock_ensure, _enqueue):
        # With the team already at its ceiling, a background build for a new shape must drop to
        # a check-only pass (run_inserts False) — otherwise the cap is computed and ignored and
        # bounds nothing.
        redis.get_client().sadd(_team_shape_set_key(self.team.pk), "an-existing-shape")
        mock_ensure.return_value = LazyComputationResult(ready=False, job_ids=[], memory_exceeded=False)
        with tags_context(trigger="webAnalyticsQueryWarming"):
            web_ensure_precomputed(
                team=self.team, runner=self._runner(), family="web_overview", ttl_seconds={"default": 3600}, table=None
            )
        assert mock_ensure.call_args.kwargs["run_inserts"] is False

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MAX_SHAPES_PER_TEAM=1)
    @mock.patch(f"{_COMMON}.enqueue_stale_revalidation")
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_user_read_never_consults_the_cap(self, mock_ensure, _enqueue):
        # User reads are already check-only; consulting the cap there would spend a Redis
        # round-trip per dashboard load and count read-only shapes against the build ceiling.
        redis.get_client().sadd(_team_shape_set_key(self.team.pk), "an-existing-shape")
        mock_ensure.return_value = LazyComputationResult(ready=False, job_ids=[], memory_exceeded=False)
        web_ensure_precomputed(
            team=self.team, runner=self._runner(), family="web_overview", ttl_seconds={"default": 3600}, table=None
        )
        # The new shape was never added to the set (cap not consulted on the read path).
        assert not redis.get_client().sismember(
            _team_shape_set_key(self.team.pk),
            compute_shape_cap_key(self._runner().query, self.team.timezone),
        )

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MAX_SHAPES_PER_TEAM=1)
    @mock.patch(f"{_COMMON}.enqueue_stale_revalidation")
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_changed_channel_rules_consume_a_distinct_shape(self, mock_ensure, _enqueue):
        mock_ensure.return_value = LazyComputationResult(ready=False, job_ids=[], memory_exceeded=False)
        with tags_context(trigger="webAnalyticsQueryWarming"):
            for rules_key in ("first-rule-set", "first-rule-set", "second-rule-set"):
                web_ensure_precomputed(
                    team=self.team,
                    runner=self._runner(),
                    family="web_overview",
                    ttl_seconds={"default": 3600},
                    table=None,
                    shape_key_extra=rules_key,
                )
        assert [call.kwargs["run_inserts"] for call in mock_ensure.call_args_list] == [True, True, False]

    @override_settings(WEB_ANALYTICS_PRECOMPUTE_MAX_SHAPES_PER_TEAM=1)
    @mock.patch(f"{_COMMON}.enqueue_stale_revalidation")
    @mock.patch(f"{_COMMON}.ensure_precomputed")
    def test_a_v3_sessions_table_consumes_a_distinct_shape(self, mock_ensure, _enqueue):
        mock_ensure.return_value = LazyComputationResult(ready=False, job_ids=[], memory_exceeded=False)
        with tags_context(trigger="webAnalyticsQueryWarming"):
            for version in (SessionTableVersion.AUTO, SessionTableVersion.V2, SessionTableVersion.V3):
                runner = self._runner()
                runner.modifiers = HogQLQueryModifiers(sessionTableVersion=version)
                web_ensure_precomputed(
                    team=self.team, runner=runner, family="web_overview", ttl_seconds={"default": 3600}, table=None
                )
        assert [call.kwargs["run_inserts"] for call in mock_ensure.call_args_list] == [True, True, False]
