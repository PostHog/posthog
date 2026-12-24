from posthog.test.base import BaseTest

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.clickhouse.query_tagging import Feature, reset_query_tags, tag_queries

from products.web_analytics.backend.warming.replay_runner import (
    build_replay_runner,
    canonicalize_lazy_replay_json,
    deepen_to_widest_warmable_range,
    maybe_expand_warming_date_range,
    maybe_opt_into_lazy_precompute,
)


class TestMaybeOptIntoLazyPrecompute(SimpleTestCase):
    def test_web_query_gets_opt_in(self) -> None:
        # If this breaks, the warmer silently stops building precompute buckets
        # for replayed shapes wherever the opt-in default still applies.
        query = {"kind": "WebStatsTableQuery", "properties": []}
        result = maybe_opt_into_lazy_precompute(query)

        self.assertIs(result["useWebAnalyticsPrecompute"], True)
        self.assertNotIn("useWebAnalyticsPrecompute", query)  # input not mutated

    @parameterized.expand(
        [
            # Non-web kinds don't carry the field; injecting it would break validation.
            ("non_web_kind", {"kind": "TrendsQuery"}),
            # An explicit user opt-out in the replayed shape is preserved.
            ("explicit_opt_out", {"kind": "WebStatsTableQuery", "useWebAnalyticsPrecompute": False}),
            ("explicit_opt_in", {"kind": "WebOverviewQuery", "useWebAnalyticsPrecompute": True}),
        ]
    )
    def test_leaves_query_untouched(self, _name: str, query: dict) -> None:
        self.assertEqual(maybe_opt_into_lazy_precompute(query), query)


class TestMaybeExpandWarmingDateRange(SimpleTestCase):
    @parameterized.expand(
        [
            # Sub-30d ranges deepen to -30d; if these stop expanding, warming
            # silently builds only ~7 days and every -14d/-28d request
            # cold-builds inline.
            ("default_7d", {"date_from": "-7d"}, "-30d"),
            ("today", {"date_from": "dStart"}, "-30d"),
            ("hours", {"date_from": "-24h"}, "-30d"),
            ("weeks", {"date_from": "-2w"}, "-30d"),
            ("no_date_range", None, "-30d"),
            # Wider or absolute ranges must stay exact — expanding would shrink
            # or shift what the user actually asked to precompute.
            ("ninety_days", {"date_from": "-90d"}, "-90d"),
            ("hours_over_30d", {"date_from": "-1000h"}, "-1000h"),
            ("weeks_over_30d", {"date_from": "-5w"}, "-5w"),
            ("one_month_can_be_31d", {"date_from": "-1m"}, "-1m"),
            ("all_time", {"date_from": "all"}, "all"),
            ("absolute", {"date_from": "2026-07-01T00:00:00"}, "2026-07-01T00:00:00"),
            ("month_start", {"date_from": "mStart"}, "mStart"),
        ]
    )
    def test_expansion(self, _name: str, date_range: dict | None, expected_date_from: str) -> None:
        query: dict = {"kind": "WebOverviewQuery", "useWebAnalyticsPrecompute": True}
        if date_range is not None:
            query["dateRange"] = date_range

        result = maybe_expand_warming_date_range(query)

        self.assertEqual(result["dateRange"]["date_from"], expected_date_from)

    def test_preserves_date_to_and_other_range_keys(self) -> None:
        query = {
            "kind": "WebStatsTableQuery",
            "useWebAnalyticsPrecompute": True,
            "dateRange": {"date_from": "-1dStart", "date_to": "-1dEnd", "explicitDate": True},
        }

        result = maybe_expand_warming_date_range(query)

        self.assertEqual(result["dateRange"], {"date_from": "-30d", "date_to": "-1dEnd", "explicitDate": True})

    @parameterized.expand(
        [
            # An opted-out shape replays on the raw path where the exact
            # result-cache row is the whole value of warming it.
            (
                "opted_out",
                {"kind": "WebOverviewQuery", "useWebAnalyticsPrecompute": False, "dateRange": {"date_from": "-7d"}},
            ),
            ("non_lazy_kind", {"kind": "WebExternalClicksTableQuery", "dateRange": {"date_from": "-7d"}}),
        ]
    )
    def test_leaves_non_precompute_replays_untouched(self, _name: str, query: dict) -> None:
        self.assertEqual(maybe_expand_warming_date_range(query), query)


class TestDeepenToWidestWarmableRange(SimpleTestCase):
    @parameterized.expand(
        [
            # Deepen to the widest exact range the shape's demand covers, so one
            # warm builds the buckets every narrower variant reuses.
            ("picks_deepest_day", "-7d", ["-7d", "-30d", "-90d"], 180, "-90d"),
            ("weeks_convert_to_days", "-7d", ["-7d", "-5w"], 180, "-5w"),  # 5w = 35d > 7d
            ("hours_are_shallow", "-90d", ["-90d", "-12h"], 180, "-90d"),  # 12h = 0d
            ("cap_boundary_is_inclusive", "-7d", ["-7d", "-180d"], 180, "-180d"),
            # Ranges past the cap can't be precomputed, so a warmable sibling must
            # win instead of an unwarmable deep one being picked and rejected.
            ("excludes_over_cap", "-7d", ["-7d", "-365d"], 180, "-7d"),
            ("picks_deepest_in_cap", "-7d", ["-7d", "-90d", "-365d"], 180, "-90d"),
            # Variable / point-in-time / unbounded forms have no monotonic depth,
            # so they never override a concrete range and are left untouched.
            ("skips_month_start", "-7d", ["-7d", "mStart"], 180, "-7d"),
            ("skips_absolute_and_all", "-14d", ["-14d", "all", "2026-01-01"], 180, "-14d"),
            ("no_exact_forms_is_noop", "mStart", ["mStart", "all"], 180, "mStart"),
            ("single_variant_is_noop", "-30d", ["-30d"], 180, "-30d"),
        ]
    )
    def test_deepening(
        self, _name: str, representative_from: str, observed: list[str], max_days: int, expected_from: str
    ) -> None:
        query = {
            "kind": "WebOverviewQuery",
            "useWebAnalyticsPrecompute": True,
            "dateRange": {"date_from": representative_from},
        }

        result = deepen_to_widest_warmable_range(query, observed, max_days)

        self.assertEqual(result["dateRange"]["date_from"], expected_from)

    @parameterized.expand(
        [
            # Deepening is confined to the lazy path and open-ended ranges, so each
            # of these must ignore the deeper -90d sibling. Opted-out and non-lazy
            # shapes replay raw — a deeper scan there is background load the tenant
            # never ran, counted only at the shallow variant. A fixed date_to can't
            # be paired with another variant's date_from (normalization dropped
            # which endpoints went together), so splicing -90d onto it could
            # reverse or balloon the span.
            (
                "opted_out",
                {"kind": "WebOverviewQuery", "useWebAnalyticsPrecompute": False, "dateRange": {"date_from": "-7d"}},
            ),
            (
                "non_lazy_kind",
                {
                    "kind": "WebExternalClicksTableQuery",
                    "useWebAnalyticsPrecompute": True,
                    "dateRange": {"date_from": "-7d"},
                },
            ),
            (
                "explicit_date_to",
                {
                    "kind": "WebOverviewQuery",
                    "useWebAnalyticsPrecompute": True,
                    "dateRange": {"date_from": "-7d", "date_to": "-1d"},
                },
            ),
        ]
    )
    def test_leaves_non_lazy_or_bounded_ranges_untouched(self, _name: str, query: dict) -> None:
        self.assertIs(deepen_to_widest_warmable_range(query, ["-7d", "-90d"], 180), query)


class TestBuildReplayRunner(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        # The warm op tags before building runners; the enrollment gate treats
        # tagged warming requests as enabled, so tests must run under the same
        # tags to exercise the production decision.
        tag_queries(team_id=self.team.pk, trigger="webAnalyticsQueryWarming", feature=Feature.CACHE_WARMUP)

    def tearDown(self) -> None:
        reset_query_tags()
        super().tearDown()

    @parameterized.expand(
        [
            # No deep demand: a sub-30d shape widens to the standard warm depth.
            ("no_deep_demand_widens_to_30d", [], "-30d"),
            # Deep demand: the replay deepens to the widest range the shape needs,
            # past the -30d default — so one warm covers the -90d variant too.
            ("deep_demand_deepens", ["-7d", "-90d"], "-90d"),
        ]
    )
    def test_lazy_eligible_shape_range(self, _name: str, observed: list[str], expected_from: str) -> None:
        # Under the warming tag even a non-enrolled team widens: building
        # buckets for not-yet-enrolled teams is the warmer's purpose.
        query = {
            "kind": "WebOverviewQuery",
            "properties": [],
            "useWebAnalyticsPrecompute": True,
            "dateRange": {"date_from": "-7d"},
        }

        plan = build_replay_runner(self.team, query, observed)

        self.assertIsNotNone(plan.runner)
        self.assertTrue(plan.lazy_eligible)
        self.assertEqual(plan.query_json["dateRange"]["date_from"], expected_from)

    @parameterized.expand(
        [
            # Shapes every lazy family rejects execute on the raw path — a deepened
            # or widened replay there is a scan the tenant never ran, outside their
            # request throttles. The deep -90d demand below must NOT be adopted:
            # its count belongs to the shallow variant, and the raw guard would let
            # it through, so an ineligible shape would replay a 90-day scan hourly.
            ("conversion_goal", {"kind": "WebOverviewQuery", "conversionGoal": {"customEventName": "purchase"}}),
            # Passes the shared gate; rejected by all three stats families
            # (paths/frustration: wrong breakdown, simple: bounce rate).
            (
                "bounce_rate_browser",
                {"kind": "WebStatsTableQuery", "breakdownBy": "Browser", "includeBounceRate": True},
            ),
        ]
    )
    def test_family_rejected_shape_replays_faithful_range(self, _name: str, extra: dict) -> None:
        query = {
            "properties": [],
            "useWebAnalyticsPrecompute": True,
            "dateRange": {"date_from": "-7d"},
            **extra,
        }

        plan = build_replay_runner(self.team, query, ["-7d", "-90d"])

        self.assertIsNotNone(plan.runner)
        self.assertFalse(plan.lazy_eligible)
        self.assertEqual(plan.query_json["dateRange"]["date_from"], "-7d")

    @parameterized.expand(
        [
            # The shared gate rejects both shapes as submitted; canonicalizing
            # before the check would erase the rejection (drop the modifier,
            # step the over-cap lookback under MAX_PRECOMPUTE_DAYS) and build
            # buckets the shape's real queries can never consume, held only to
            # the lazy demand floor instead of the raw one.
            ("uuid_join_mode", {"modifiers": {"sessionsV2JoinMode": "uuid"}}, ["-7d"], "-7d"),
            ("only_over_cap_demand", {"dateRange": {"date_from": "-400d"}}, ["-400d"], "-400d"),
        ]
    )
    def test_ineligible_shape_is_not_canonicalized_into_eligibility(
        self, _name: str, extra: dict, observed: list[str], expected_from: str
    ) -> None:
        query = {
            "kind": "WebOverviewQuery",
            "properties": [],
            "useWebAnalyticsPrecompute": True,
            "dateRange": {"date_from": "-7d"},
            **extra,
        }

        plan = build_replay_runner(self.team, query, observed)

        self.assertIsNotNone(plan.runner)
        self.assertFalse(plan.lazy_eligible)
        self.assertEqual(plan.query_json["dateRange"]["date_from"], expected_from)
        self.assertEqual(plan.query_json, query)

    def test_outside_warming_context_gate_fails_closed(self) -> None:
        reset_query_tags()
        query = {
            "kind": "WebOverviewQuery",
            "properties": [],
            "useWebAnalyticsPrecompute": True,
            "dateRange": {"date_from": "-7d"},
        }

        plan = build_replay_runner(self.team, query, [])

        self.assertIsNotNone(plan.runner)
        self.assertFalse(plan.lazy_eligible)
        self.assertEqual(plan.query_json["dateRange"]["date_from"], "-7d")

    @parameterized.expand(
        [
            # A snapshot rotation that flips the representative to a sibling
            # variant — compare toggled, a different sub-30d preset — must not
            # rotate the staleness cache key; before canonicalization every such
            # flip re-warmed the shape even though its buckets were fresh.
            (
                "overview_compare_and_preset_variant",
                {"kind": "WebOverviewQuery", "properties": []},
                {"dateRange": {"date_from": "wStart"}, "compareFilter": {"compare": True}},
            ),
            (
                "stats_limit_variant",
                {"kind": "WebStatsTableQuery", "properties": [], "breakdownBy": "Browser"},
                {"dateRange": {"date_from": "dStart"}, "limit": 50},
            ),
        ]
    )
    def test_representative_variants_share_one_cache_key(self, _name: str, shape: dict, variant_extra: dict) -> None:
        base = {**shape, "useWebAnalyticsPrecompute": True, "dateRange": {"date_from": "-7d"}}
        variant = {**base, **variant_extra}

        base_plan = build_replay_runner(self.team, base, ["-7d"])
        variant_plan = build_replay_runner(self.team, variant, ["-7d"])

        assert base_plan.runner is not None and variant_plan.runner is not None
        self.assertTrue(base_plan.lazy_eligible)
        self.assertTrue(variant_plan.lazy_eligible)
        self.assertEqual(base_plan.runner.get_cache_key(), variant_plan.runner.get_cache_key())


class TestCanonicalizeLazyReplay(SimpleTestCase):
    @parameterized.expand(
        [
            ("steps_up_to_next_multiple", "-31d", "-45d"),
            ("on_step_unchanged", "-45d", "-45d"),
            ("weeks_convert_then_step", "-6w", "-45d"),
            # 721h is just over 30 days; flooring to -30d would leave the
            # oldest partial day of the real request's span cold.
            ("hours_round_up", "-721h", "-45d"),
            ("cap_holds", "-90d", "-90d"),
        ]
    )
    def test_lookback_steps(self, _name: str, date_from: str, expected: str) -> None:
        query = {
            "kind": "WebOverviewQuery",
            "useWebAnalyticsPrecompute": True,
            "dateRange": {"date_from": date_from},
        }

        self.assertEqual(canonicalize_lazy_replay_json(query)["dateRange"]["date_from"], expected)

    def test_variant_fields_dropped_shape_fields_kept(self) -> None:
        query = {
            "kind": "WebStatsTableQuery",
            "useWebAnalyticsPrecompute": True,
            "properties": [{"key": "$host", "value": "posthog.com", "type": "event"}],
            "breakdownBy": "Browser",
            "filterTestAccounts": True,
            "dateRange": {"date_from": "-30d"},
            "compareFilter": {"compare": True},
            "limit": 50,
            "modifiers": {"sessionTableVersion": "v2"},
            "version": 2,
        }

        canonical = canonicalize_lazy_replay_json(query)

        for dropped in ("compareFilter", "limit", "modifiers", "version"):
            self.assertNotIn(dropped, canonical)
        self.assertEqual(canonical["properties"], query["properties"])
        self.assertEqual(canonical["breakdownBy"], "Browser")
        self.assertIs(canonical["filterTestAccounts"], True)
        self.assertIs(canonical["useWebAnalyticsPrecompute"], True)

    @parameterized.expand(
        [
            (
                "non_lazy_kind",
                {"kind": "WebExternalClicksTableQuery", "useWebAnalyticsPrecompute": True, "compareFilter": {}},
            ),
            ("opted_out", {"kind": "WebOverviewQuery", "useWebAnalyticsPrecompute": False, "compareFilter": {}}),
        ]
    )
    def test_off_lazy_path_is_untouched(self, _name: str, query: dict) -> None:
        self.assertIs(canonicalize_lazy_replay_json(query), query)

    @parameterized.expand(
        [
            # A bounded span keeps its faithful range for the same reason
            # deepening skips it, and non-exact forms have no monotonic depth
            # to step — both still shed the variant fields.
            ("bounded_range", {"date_from": "-7d", "date_to": "-1d"}),
            ("month_start", {"date_from": "mStart"}),
        ]
    )
    def test_unsteppable_ranges_keep_span_but_shed_variant_fields(self, _name: str, date_range: dict) -> None:
        query = {
            "kind": "WebOverviewQuery",
            "useWebAnalyticsPrecompute": True,
            "dateRange": date_range,
            "compareFilter": {"compare": True},
        }

        canonical = canonicalize_lazy_replay_json(query)

        self.assertEqual(canonical["dateRange"], date_range)
        self.assertNotIn("compareFilter", canonical)
