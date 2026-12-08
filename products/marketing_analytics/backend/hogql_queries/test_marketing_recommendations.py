from dataclasses import replace

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import MarketingAnalyticsRecommendationResolution

from products.marketing_analytics.backend.hogql_queries.brand_matcher import BrandMatcher
from products.marketing_analytics.backend.hogql_queries.marketing_recommendations import (
    PER_RULE_LIMIT,
    SEARCH_CONSOLE_PERFORMANCE_URL,
    SEARCH_CONSOLE_URL,
    ActiveKeyword,
    Ad,
    AdGroupAds,
    CampaignAssets,
    CampaignStats,
    CampaignVisits,
    ExcludedSearch,
    FlaggedAd,
    Keyword,
    KeywordTracking,
    LinkedAssets,
    NegativeKeyword,
    NetworkSpend,
    OrganicQueryStats,
    PolicyAds,
    PolicyTopic,
    RankingPage,
    RecommendationInputs,
    SearchTermStats,
    SpendChange,
    TermKeywordStats,
    apply_resolutions,
    dedupe_account_agnostic_rules,
    hidden_search_spend,
    recommend,
)
from products.marketing_analytics.backend.hogql_queries.recommendation_identity import validate_identity
from products.marketing_analytics.backend.hogql_queries.recommendation_settings import RecommendationSettings

COPY = ("Product analytics for teams", "Understand your users")
TRADEMARK = PolicyTopic(topic="TRADEMARKS_IN_AD_TEXT", type="PROHIBITED", texts=("Acme", "Acme Pro"))
DESCRIPTIVE = PolicyTopic(topic="LANGUAGE_DETECTED", type="DESCRIPTIVE")
ALCOHOL = PolicyTopic(topic="ALCOHOL", type="LIMITED")
GENERIC_POLICY_FIX = (
    "Edit the ad text or landing page so it follows the policy, then save. Saving sends the ad to review again."
)


def _campaign(**overrides: object) -> CampaignStats:
    values: dict = {
        "id": "c1",
        "name": "Search",
        "channel_type": "SEARCH",
        "primary_status": "ELIGIBLE",
        "status_reasons": (),
        "daily_budget": 100.0,
        "recommended_daily_budget": None,
        "cost": 1000.0,
        "conversions": 10.0,
        "impression_share": 0.5,
        "lost_to_budget": 0.1,
        "lost_to_rank": 0.1,
        **overrides,
    }
    return CampaignStats(**values)


def _term(
    term: str, campaign_id: str, cost: float, conversions: float, clicks: float = 10, impressions: float = 100
) -> SearchTermStats:
    return SearchTermStats(
        term=term,
        campaign_id=campaign_id,
        clicks=clicks,
        impressions=impressions,
        cost=cost,
        conversions=conversions,
        status="NONE",
    )


# Fixtures use small counts, so only the tests of the data floors set them.
LOW_DATA_SETTINGS = RecommendationSettings(min_campaign_conversions=1)
FLOORS = RecommendationSettings(min_campaign_conversions=15)


def _inputs(
    campaigns: tuple[CampaignStats, ...] = (),
    terms: tuple[SearchTermStats, ...] = (),
    organic: tuple[OrganicQueryStats, ...] = (),
    term_keywords: tuple[TermKeywordStats, ...] = (),
    ranking_pages: tuple[RankingPage, ...] = (),
    keywords: tuple[Keyword, ...] = (),
    settings: RecommendationSettings = LOW_DATA_SETTINGS,
) -> RecommendationInputs:
    return RecommendationInputs(
        keywords=keywords,
        term_keywords=term_keywords,
        ranking_pages=ranking_pages,
        campaigns=campaigns,
        search_terms=terms,
        organic_queries=organic,
        site_urls=("sc-domain:example.com",),
        currency="USD",
        days=30,
        customer_id="1234567890",
        settings=settings,
    )


class TestMarketingRecommendations(SimpleTestCase):
    @parameterized.expand(
        [
            ("cpa_below_target", ("BUDGET_CONSTRAINED",), "ELIGIBLE", 300.0, {"target_cpa": 200.0}, (), True),
            ("no_google_recommendation", ("BUDGET_CONSTRAINED",), "ELIGIBLE", None, {}, (), False),
            ("not_budget_constrained", ("UNKNOWN",), "ELIGIBLE", 300.0, {}, (), False),
            ("paused_campaign", ("BUDGET_CONSTRAINED",), "PAUSED", 300.0, {}, (), False),
            ("cpa_above_target", ("BUDGET_CONSTRAINED",), "ELIGIBLE", 300.0, {"target_cpa": 50.0}, (), False),
            (
                "brand_campaign",
                ("BUDGET_CONSTRAINED",),
                "ELIGIBLE",
                300.0,
                {"target_cpa": 200.0},
                (_term("example login", "c1", 1000, 10),),
                False,
            ),
            (
                "extra_spend_paid_off",
                ("BUDGET_CONSTRAINED",),
                "ELIGIBLE",
                300.0,
                {
                    "target_cpa": 200.0,
                    "spend_change": SpendChange(
                        days=30, previous_cost=500, previous_conversions=16, current_cost=1000, current_conversions=40
                    ),
                },
                (),
                True,
            ),
            (
                "extra_spend_cost_too_much_per_conversion",
                ("BUDGET_CONSTRAINED",),
                "ELIGIBLE",
                300.0,
                {
                    "target_cpa": 200.0,
                    "spend_change": SpendChange(
                        days=30, previous_cost=500, previous_conversions=32, current_cost=1000, current_conversions=40
                    ),
                },
                (),
                False,
            ),
            (
                "extra_spend_bought_no_conversions",
                ("BUDGET_CONSTRAINED",),
                "ELIGIBLE",
                300.0,
                {
                    "target_cpa": 200.0,
                    "spend_change": SpendChange(
                        days=30, previous_cost=500, previous_conversions=40, current_cost=1000, current_conversions=40
                    ),
                },
                (),
                False,
            ),
            (
                "too_few_conversions_to_judge_its_cpa",
                ("BUDGET_CONSTRAINED",),
                "ELIGIBLE",
                300.0,
                {"target_cpa": 200.0, "cost": 1000.0, "conversions": 10.0},
                (),
                False,
            ),
            (
                "too_few_conversions_to_judge_extra_spend",
                ("BUDGET_CONSTRAINED",),
                "ELIGIBLE",
                300.0,
                {
                    "target_cpa": 200.0,
                    "spend_change": SpendChange(
                        days=30, previous_cost=500, previous_conversions=16, current_cost=1000, current_conversions=14
                    ),
                },
                (),
                True,
            ),
            (
                "spend_barely_changed",
                ("BUDGET_CONSTRAINED",),
                "ELIGIBLE",
                300.0,
                {
                    "target_cpa": 200.0,
                    "spend_change": SpendChange(
                        days=30, previous_cost=950, previous_conversions=40, current_cost=1000, current_conversions=40
                    ),
                },
                (),
                True,
            ),
        ]
    )
    def test_budget_rule_needs_a_budget_limit_google_recommendation_and_cpa_within_benchmark(
        self,
        _name: str,
        reasons: tuple[str, ...],
        status: str,
        recommended: float | None,
        overrides: dict[str, object],
        terms: tuple[SearchTermStats, ...],
        expected: bool,
    ) -> None:
        campaign = _campaign(
            **{
                "cost": 2000.0,
                "conversions": 20.0,
                "status_reasons": reasons,
                "primary_status": status,
                "recommended_daily_budget": recommended,
                **overrides,
            }
        )
        rules = [
            rec for rec in recommend(_inputs((campaign,), terms, settings=FLOORS)) if rec.rule == "budget_constrained"
        ]
        assert bool(rules) == expected
        if expected:
            assert rules[0].action == "Raise the daily budget from $100 to $300"
            assert rules[0].impact == 6000
            assert rules[0].cpa is not None
            assert (rules[0].cpa.value, rules[0].cpa.benchmark) == (100, 200)
            steps = rules[0].steps or []
            assert [step.copyValue for step in steps if step.copyValue][-1] == "300"
            assert all(step.linkText and step.linkText in step.text for step in steps if step.url)
            assert rules[0].reason.endswith(
                " In the 30 days up to 7 days ago it spent $500 more than in the 30 days before and got 24 more Google "
                "Ads conversions, about $21 each."
            ) == (_name == "extra_spend_paid_off")

    @parameterized.expand(
        [
            ("under_one_percent_of_account_spend", 500.0, True),
            ("one_percent_or_more", 1000.0, False),
        ]
    )
    def test_minor_marks_impact_under_one_percent_of_monthly_account_spend(
        self, _name: str, wasted: float, expected: bool
    ) -> None:
        campaign = _campaign(cost=100000, conversions=1000, status_reasons=("HAS_ADS_DISAPPROVED",))
        terms = (_term("product analytics", "c1", 99000, 1000), _term("waste", "c1", wasted, 0))
        inputs = replace(_inputs((campaign,), terms), days=15)

        recs = {rec.rule.value: rec for rec in recommend(inputs)}

        assert (recs["spend_without_conversions"].impact, recs["spend_without_conversions"].minor) == (
            wasted * 2,
            expected,
        )
        assert recs["policy_limited"].minor is False

    @parameterized.expand(
        [
            (
                "cheap_campaign_losing_impressions",
                "Cheap",
                None,
                "scale_campaign",
                50.0,
                133.33,
                "account",
                "at or below the account's",
            ),
            ("expensive_campaign", "Expensive", None, "review_campaign", 600.0, 133.33, "account", "4.5x"),
            ("bids_to_a_target_cpa", "Expensive", 150.0, "review_campaign", 600.0, 150.0, "target_cpa", "4.0x"),
        ]
    )
    def test_campaign_cpa_fields_and_reason_name_the_benchmark(
        self,
        _name: str,
        subject: str,
        target_cpa: float | None,
        rule: str,
        value: float,
        benchmark: float,
        source: str,
        reason_benchmark: str,
    ) -> None:
        campaigns = (
            _campaign(id="a", name="Cheap", cost=1000, conversions=20, lost_to_budget=0.3, lost_to_rank=0.2),
            _campaign(id="b", name="Expensive", cost=3000, conversions=5, target_cpa=target_cpa),
            _campaign(id="c", name="Average", cost=2000, conversions=20),
        )

        rec = next(rec for rec in recommend(_inputs(campaigns)) if rec.subject == subject)

        assert rec.rule == rule
        assert rec.cpa is not None
        assert rec.cpa.model_dump(mode="json") == {
            "value": value,
            "benchmark": benchmark,
            "benchmarkSource": source,
            "bestCampaign": 50.0,
            "worstCampaign": 600.0,
        }
        assert reason_benchmark in rec.reason
        assert rec.steps
        assert all(step.linkText and step.linkText in step.text for step in rec.steps if step.url)

    @parameterized.expand(
        [
            ("loses_more_to_budget", 0.3, 0.2, None, "Click its budget"),
            ("loses_more_to_rank", 0.1, 0.4, None, "raise the bids"),
            ("loses_more_to_rank_on_a_target_cpa", 0.1, 0.4, 100.0, "raise the target CPA"),
            (
                "extra_spend_cost_too_much_per_conversion",
                0.3,
                0.2,
                None,
                None,
                SpendChange(
                    days=30, previous_cost=500, previous_conversions=36, current_cost=1000, current_conversions=40
                ),
            ),
        ]
    )
    def test_scale_campaign_step_matches_what_limits_it(
        self,
        _name: str,
        lost_to_budget: float,
        lost_to_rank: float,
        target_cpa: float | None,
        expected: str | None,
        spend_change: SpendChange | None = None,
    ) -> None:
        campaigns = (
            _campaign(
                id="a",
                name="Cheap",
                cost=1000,
                conversions=20,
                lost_to_budget=lost_to_budget,
                lost_to_rank=lost_to_rank,
                target_cpa=target_cpa,
                spend_change=spend_change,
            ),
            _campaign(id="b", name="Expensive", cost=3000, conversions=5),
            _campaign(id="c", name="Average", cost=2000, conversions=20),
        )

        recs = [rec for rec in recommend(_inputs(campaigns)) if rec.rule == "scale_campaign"]

        if expected is None:
            assert recs == []
        else:
            assert expected in (recs[0].steps or [])[1].text

    @parameterized.expand(
        [
            ("spent_less_than_the_bar", 200.0, 0.0, None),
            (
                "spent_past_the_bar",
                360.0,
                0.0,
                "Spent $360 (4.3x the account's non-brand CPA) with no non-brand conversions.",
            ),
            ("only_brand_spend_past_the_bar", 360.0, 160.0, None),
            ("conversions_not_measured", 360.0, 0.0, None, False),
        ]
    )
    def test_campaign_without_conversions_needs_enough_spend_to_review(
        self, _name: str, cost: float, brand_cost: float, reason: str | None, measured: bool = True
    ) -> None:
        campaigns = (
            _campaign(id="a", name="Converting", cost=1000, conversions=20),
            _campaign(id="b", name="Silent", cost=cost, conversions=0, conversions_measured=measured),
            _campaign(id="c", name="Average", cost=2000, conversions=20),
        )
        terms = (
            (
                _term("example", "b", cost=brand_cost, conversions=0),
                _term("other", "b", cost=cost - brand_cost, conversions=0),
            )
            if brand_cost
            else ()
        )

        reviews = [rec for rec in recommend(_inputs(campaigns, terms)) if rec.rule == "review_campaign"]

        pause = (
            "If after two weeks it still has no non-brand conversions, or its non-brand CPA is more than 3x "
            "the account's non-brand CPA, pause it in Campaigns."
        )
        assert [(rec.subject, rec.reason, (rec.steps or [])[-1].text) for rec in reviews] == (
            [("Silent", reason, pause)] if reason else []
        )

    def test_conversions_without_cost_leave_no_benchmark(self) -> None:
        campaigns = (
            _campaign(id="c1", cost=0, conversions=20),
            _campaign(id="c2", name="Other", cost=500, conversions=0, channel_type="PERFORMANCE_MAX"),
        )
        terms = (_term("free", "c1", cost=0, conversions=20), _term("waste", "c2", cost=500, conversions=0))

        recs = recommend(_inputs(campaigns, terms))

        assert all(rec.cpa is None or rec.cpa.benchmark is None for rec in recs)

    @parameterized.expand(
        [
            ("few_conversions_use_the_account", 10, None, 100.0, "account", "3.0x the account's non-brand CPA"),
            ("enough_conversions_use_the_campaign", 20, None, 50.0, "campaign", "6.0x the campaign's non-brand CPA"),
            ("target_cpa_wins", 20, 120.0, 120.0, "target_cpa", "2.5x the campaign's target CPA"),
            (
                "performance_max_only_account",
                10,
                None,
                100.0,
                "account",
                "3.0x the account's non-brand CPA",
                "PERFORMANCE_MAX",
            ),
        ]
    )
    def test_search_terms_are_judged_against_their_campaigns_benchmark(
        self,
        _name: str,
        conversions: float,
        target_cpa: float | None,
        benchmark: float,
        source: str,
        reason: str,
        channel: str = "SEARCH",
    ) -> None:
        campaigns = (
            _campaign(id="brand", name="Brand", cost=100, conversions=100),
            _campaign(id="c1", cost=1000, conversions=conversions, target_cpa=target_cpa, channel_type=channel),
            _campaign(id="c2", name="Other", cost=1000, conversions=20 - conversions, channel_type=channel),
        )
        terms = (
            _term("example", "brand", cost=100, conversions=100),
            _term("converter", "c1", cost=700, conversions=conversions),
            _term("waste", "c1", cost=300, conversions=0),
        )

        waste = next(rec for rec in recommend(_inputs(campaigns, terms, settings=FLOORS)) if rec.subject == "waste")

        assert waste.rule == "spend_without_conversions"
        assert waste.cpa is not None
        assert (waste.cpa.benchmark, waste.cpa.benchmarkSource) == (benchmark, source)
        assert reason in waste.reason

    def test_campaigns_sharing_a_budget_get_one_budget_recommendation(self) -> None:
        shared = {"status_reasons": ("BUDGET_CONSTRAINED",), "recommended_daily_budget": 300.0, "budget_id": "b1"}
        campaigns = (
            _campaign(id="c2", name="Search 2", **shared),
            _campaign(id="c1", **shared),
            _campaign(id="c3", name="Search 3", status_reasons=("BUDGET_CONSTRAINED",), recommended_daily_budget=200.0),
        )

        budget_rows = [rec for rec in recommend(_inputs(campaigns)) if rec.rule == "budget_constrained"]

        assert [(rec.subject, rec.identity.campaign_id, rec.identity.subject) for rec in budget_rows] == [
            ("Search", "", "b1"),
            ("Search 3", "c3", ""),
        ]

    @parameterized.expand(
        [
            (
                "campaign_renamed",
                (_campaign(name="Search", status_reasons=("HAS_ADS_DISAPPROVED",)),),
                (_campaign(name="Search 2026", status_reasons=("HAS_ADS_DISAPPROVED",)),),
                (),
                (),
                ("policy_limited", "1234567890", "c1", ""),
            ),
            (
                "another_campaign_spends_most_on_the_term_in_the_new_range",
                (_campaign(), _campaign(id="c2", name="Replay")),
                (_campaign(), _campaign(id="c2", name="Replay")),
                (_term("spy website traffic", "c1", 500, 0), _term("product analytics", "c1", 500, 10)),
                (_term("spy website traffic", "c2", 500, 0), _term("product analytics", "c1", 500, 10)),
                ("spend_without_conversions", "1234567890", "", "spy website traffic"),
            ),
        ]
    )
    def test_identity_stays_the_same_across_runs(
        self,
        _name: str,
        campaigns_before: tuple[CampaignStats, ...],
        campaigns_after: tuple[CampaignStats, ...],
        terms_before: tuple[SearchTermStats, ...],
        terms_after: tuple[SearchTermStats, ...],
        expected: tuple[str, str, str, str],
    ) -> None:
        rule = expected[0]
        before, after = (
            [rec for rec in recommend(_inputs(campaigns, terms)) if rec.rule == rule]
            for campaigns, terms in ((campaigns_before, terms_before), (campaigns_after, terms_after))
        )

        identity = [
            (rec.identity.rule, rec.identity.customer_id, rec.identity.campaign_id, rec.identity.subject)
            for rec in before
        ]
        assert identity == [expected]
        assert [rec.key for rec in before] == [rec.key for rec in after]
        for rec in before:
            validate_identity(rec.identity)

    def test_per_rule_limit_shows_the_top_unresolved_recommendations(self) -> None:
        terms = (
            *(_term(f"waste term {i:02d}", "c1", cost=500 + i, conversions=0) for i in range(12)),
            _term("product analytics", "c1", cost=500, conversions=100),
        )
        candidates = recommend(_inputs((_campaign(),), terms))

        def wasted(
            resolutions: dict[str, MarketingAnalyticsRecommendationResolution], include_resolved: bool
        ) -> list[tuple[str, str | None]]:
            return [
                (rec.subject, rec.resolution.resolution if rec.resolution else None)
                for rec in apply_resolutions(candidates, resolutions, include_resolved=include_resolved)
                if rec.rule == "spend_without_conversions"
            ]

        first = wasted({}, include_resolved=False)
        assert len(first) == 10
        dismissed = {
            rec.key: MarketingAnalyticsRecommendationResolution(
                id=str(i), resolution="dismissed", resolved_at="2026-01-01T00:00:00+00:00"
            )
            for i, rec in enumerate(candidates)
            if (rec.subject, None) in first
        }

        assert wasted(dismissed, include_resolved=False) == [("waste term 01", None), ("waste term 00", None)]
        annotated = wasted(dismissed, include_resolved=True)
        assert annotated[:2] == [("waste term 01", None), ("waste term 00", None)]
        assert sorted(annotated[2:]) == sorted((subject, "dismissed") for subject, _ in first)

        organic = tuple(
            OrganicQueryStats(query=f"{word} analysis", clicks=20, impressions=2000, position=12.0)
            for word in (
                *("funnel", "cohort", "retention", "trend", "path", "lifecycle"),
                *("stickiness", "survey", "experiment", "heatmap", "replay", "warehouse"),
            )
        )
        cheap_account = recommend(
            _inputs(
                (_campaign(),),
                tuple(_term(query.query, "c1", cost=100, conversions=5) for query in organic[:6]),
                organic,
            )
        )
        costly_account = recommend(
            replace(
                _inputs(
                    (_campaign(),),
                    tuple(_term(query.query, "c1", cost=900, conversions=5) for query in organic[6:]),
                    organic,
                ),
                customer_id="9876543210",
            )
        )
        striking = [
            rec.subject
            for rec in apply_resolutions(
                dedupe_account_agnostic_rules(cheap_account + costly_account), {}, include_resolved=False
            )
            if rec.rule == "striking_distance"
        ]
        assert len(striking) == 10
        assert {query.query for query in organic[6:]} <= set(striking)

    @parameterized.expand(
        [
            ("domain_property", "sc-domain:example.com", {"example"}),
            ("url_prefix_subdomain", "https://app.example.com/", {"example"}),
            ("country_code_domain", "https://www.example.co.uk/", {"example"}),
            ("private_suffix", "https://example.github.io/", {"example"}),
            ("multi_label_suffix", "sc-domain:example.com.br", {"example"}),
            ("label_too_short_to_match_safely", "sc-domain:ab.io", set()),
        ]
    )
    def test_brand_comes_from_the_registrable_domain(self, _name: str, site_url: str, expected: set[str]) -> None:
        assert BrandMatcher.resolve(None, [site_url]).compact_names == expected

    @parameterized.expand(
        [
            ("site_domain_when_nothing_is_saved", None, "myexample pricing", "example"),
            ("site_domain_misspelled", None, "exampel", "example", False),
            ("saved_names_replace_the_site_domain", ["Acme"], "example pricing", None),
            ("accents_and_case", ["Café Olé"], "cafe ole precios", "Café Olé"),
            ("hyphen_searched_as_words", ["Coca-Cola"], "coca cola zero", "Coca-Cola"),
            ("hyphen_searched_joined", ["Coca-Cola"], "cocacola zero", "Coca-Cola"),
            ("apostrophe_searched_joined", ["McDonald's"], "mcdonalds menu", "McDonald's"),
            ("joined_form_of_a_spaced_name", ["post hog"], "posthog pricing", "post hog"),
            ("spaced_form", ["post hog"], "post hog pricing", "post hog"),
            ("spaced_form_of_a_joined_name", ["PostHog"], "post hog pricing", "PostHog"),
            ("part_of_another_word", ["hub"], "github pricing", None),
            ("short_name_has_no_misspellings", ["acme"], "acne", None),
            ("long_name_misspelled", ["example"], "exampel", "example", False),
            ("empty_list_names_no_brand", [], "example", None),
        ]
    )
    def test_brand_matcher_spells_saved_names_as_whole_words(
        self, _name: str, brand_names: list[str] | None, term: str, expected: str | None, exact: bool = True
    ) -> None:
        matcher = BrandMatcher.resolve(brand_names, ["sc-domain:example.com"])
        spelled, named = matcher.spelled_by(term), matcher.named_in(term)

        assert (spelled.name if spelled else None) == expected
        assert (named.name if named else None) == (expected if exact else None)

    @parameterized.expand(
        [
            ("site_domain", None, "acme pricing", None, None),
            ("saved_brand_name", ("acme",), "acme pricing", 'Add "acme" as a negative keyword', '"acme"'),
            (
                "joined_form_of_a_spaced_name",
                ("Acme Labs",),
                "acmelabs pricing",
                'Add "Acme Labs" as a negative keyword',
                '"Acme Labs"\n"acmelabs"',
            ),
            (
                "spaced_form_of_a_joined_name",
                ("PostHog",),
                "post hog pricing",
                'Add "PostHog" as a negative keyword',
                '"PostHog"\n"post hog"',
            ),
            ("accented_name", ("Café",), "café pricing", 'Add "Café" as a negative keyword', '"Café"\n"cafe"'),
            (
                "punctuated_name",
                ("McDonald's",),
                "mcdonald's menu",
                'Add "McDonald\'s" as a negative keyword',
                '"McDonald\'s"\n"mcdonalds"',
            ),
            (
                "punctuated_search_of_a_plain_name",
                ("Mcdonalds",),
                "mcdonald's menu",
                'Add "Mcdonalds" as a negative keyword',
                '"Mcdonalds"\n"mcdonald\'s"',
            ),
            (
                "bracketed_search_of_a_plain_name",
                ("Mcdonalds",),
                "(mcdonald's) menu",
                'Add "Mcdonalds" as a negative keyword',
                '"Mcdonalds"\n"mcdonald\'s"',
            ),
            (
                "separator_before_the_brand",
                ("Mcdonalds",),
                "burger king vs - mcdonald's",
                'Add "Mcdonalds" as a negative keyword',
                '"Mcdonalds"\n"mcdonald\'s"',
            ),
            (
                "invalid_keyword_character_falls_back",
                ("Mcdonalds",),
                "mc*donalds menu",
                'Add "Mcdonalds" as a negative keyword',
                '"Mcdonalds"\n"mc donalds"',
            ),
            (
                "accented_search_of_a_plain_name",
                ("Cafe",),
                "café pricing",
                'Add "Cafe" as a negative keyword',
                '"Cafe"\n"café"',
            ),
        ]
    )
    def test_saved_brand_names_decide_which_searches_leak_brand(
        self,
        _name: str,
        brand_names: tuple[str, ...] | None,
        term: str,
        action: str | None,
        negatives: str | None,
    ) -> None:
        campaign = _campaign(id="generic", name="Generic", cost=2000, conversions=20)
        terms = (
            _term(term, "generic", cost=800, conversions=1),
            _term("product analytics", "generic", cost=1200, conversions=19),
        )
        settings = replace(LOW_DATA_SETTINGS, brand_names=brand_names)

        leaks = [rec for rec in recommend(_inputs((campaign,), terms, settings=settings)) if rec.rule == "brand_leak"]

        assert [rec.action for rec in leaks] == ([action] if action else [])
        if negatives:
            assert [step.copyValue for step in leaks[0].steps or [] if step.copyValue] == ["Generic", negatives]

    @parameterized.expand(
        [
            ("brand_conversions_under_the_leak_share", 80, 18, {"review_campaign"}),
            ("leaking_brand_spend", 800, 2, {"brand_leak"}),
            # The negated leak card counts as applied and leaves the list, so the spend advice comes back.
            ("leak_already_negated", 800, 2, {"brand_leak", "scale_campaign", "budget_constrained"}, True),
            # PostHog conversions keep the brand sign ups from before the negative, so the advice still waits.
            ("leak_negated_with_posthog_conversions", 800, 2, {"brand_leak"}, True, True),
            ("no_brand_spend", 0, 0, {"scale_campaign", "budget_constrained"}),
        ]
    )
    def test_campaign_gets_spend_more_advice_only_on_non_brand_cpa_without_a_brand_leak(
        self,
        _name: str,
        brand_cost: float,
        brand_conversions: int,
        expected: set[str],
        negated: bool = False,
        posthog_conversions: bool = False,
    ) -> None:
        brand_campaign = _campaign(id="brand", name="Brand", cost=500, conversions=100)
        generic = _campaign(
            id="generic",
            name="Generic",
            cost=2000,
            conversions=20,
            lost_to_budget=0.3,
            lost_to_rank=0.3,
            status_reasons=("BUDGET_CONSTRAINED",),
            recommended_daily_budget=200.0,
        )
        other = _campaign(id="other", name="Other", cost=3000, conversions=30)
        terms = (
            _term("example", "brand", cost=500, conversions=100),
            _term("example pricing", "generic", cost=brand_cost, conversions=brand_conversions),
            _term("product analytics", "generic", cost=2000 - brand_cost, conversions=20 - brand_conversions),
            _term("session replay", "other", cost=3000, conversions=30),
        )

        excluded = frozenset({ExcludedSearch(term="example pricing", campaign_id="generic")} if negated else ())

        recs = recommend(
            replace(
                _inputs((brand_campaign, generic, other), terms),
                excluded_searches=excluded,
                search_term_conversions=not posthog_conversions,
            )
        )

        assert {rec.rule.value for rec in recs if rec.subject == "Generic" and rec.level == "campaign"} == expected

    @parameterized.expand(
        [
            (
                "google_ads_conversions",
                True,
                3,
                {
                    ("review_campaign", "Leaky"),
                    ("content_gap", "feature flags"),
                    ("content_gap", "session replay"),
                    ("spend_without_conversions", "free analytics"),
                },
                False,
            ),
            # Counted in the benchmark, Leaky would raise it enough to stay out of review itself.
            (
                "posthog_conversions_leave_leaks_out_of_the_benchmark",
                False,
                3,
                {("review_campaign", "Leaky")},
                True,
            ),
            # Subtracting its 2 Google Ads brand conversions would leave 2 and put Leaky at 3x the benchmark.
            ("posthog_conversions_keep_brand_conversions", False, 4, set(), False),
        ]
    )
    def test_search_term_conversions_decide_term_rules_and_leaking_cpas(
        self,
        _name: str,
        search_term_conversions: bool,
        leaky_conversions: int,
        expected: set[tuple[str, str]],
        lists_costly_searches: bool,
    ) -> None:
        campaigns = (
            _campaign(id="leaky", name="Leaky", cost=2000, conversions=leaky_conversions),
            _campaign(id="cheap", name="Cheap", cost=1000, conversions=10),
            _campaign(id="pricey", name="Pricey", cost=3000, conversions=10),
        )
        terms = (
            _term("example", "leaky", cost=800, conversions=2),
            _term("product analytics", "leaky", cost=1200, conversions=1),
            _term("session replay", "cheap", cost=1000, conversions=10),
            _term("feature flags", "pricey", cost=2400, conversions=10),
            _term("free analytics", "pricey", cost=600, conversions=0),
        )

        recs = recommend(replace(_inputs(campaigns, terms), search_term_conversions=search_term_conversions))

        leak = next(rec for rec in recs if rec.rule == "brand_leak")
        assert ("with 2 conversions" in leak.reason) is search_term_conversions
        assert {(rec.rule.value, rec.subject) for rec in recs if rec.rule != "brand_leak"} == expected
        review_steps = [step.text for rec in recs if rec.rule == "review_campaign" for step in rec.steps or []]
        assert any('spent the most: "product analytics"' in text for text in review_steps) is lists_costly_searches

    def test_leaking_search_campaigns_leave_no_benchmark_instead_of_falling_back(self) -> None:
        # The fallback is for accounts without Search campaigns, so a leaking Search campaign must not slip back in.
        leaky = _campaign(id="leaky", name="Leaky", cost=2000, conversions=40)
        pmax = _campaign(
            id="pmax",
            name="PMax",
            channel_type="PERFORMANCE_MAX",
            cost=1000,
            conversions=20,
            status_reasons=("BUDGET_CONSTRAINED",),
            recommended_daily_budget=200.0,
        )
        terms = (
            _term("example", "leaky", cost=800, conversions=0),
            _term("product analytics", "leaky", cost=1200, conversions=0),
        )

        recs = recommend(replace(_inputs((leaky, pmax), terms), search_term_conversions=False))

        assert not any(rec.rule == "budget_constrained" for rec in recs)

    @parameterized.expand(
        [
            ("misspelling_is_blocked_too", "NONE", '"example"\n"exampel"'),
            ("misspelling_bought_on_purpose", "ADDED", '"example"'),
        ]
    )
    def test_brand_leak_negates_the_brand_when_the_top_search_is_a_misspelling(
        self, _name: str, misspelling_status: str, negatives: str
    ) -> None:
        campaign = _campaign(id="generic", name="Generic", cost=2000, conversions=20)
        terms = (
            replace(_term("exampel", "generic", cost=600, conversions=1), status=misspelling_status),
            _term("example pricing", "generic", cost=200, conversions=1),
            _term("analytics tool", "generic", cost=100, conversions=1),
            _term("product analytics", "generic", cost=1200, conversions=18),
        )
        # A generic search the site ranks first for also counts as brand, but it is no misspelling.
        organic = (
            OrganicQueryStats(query="exampel", clicks=100, impressions=200, position=1.0),
            OrganicQueryStats(query="analytics tool", clicks=90, impressions=200, position=1.0),
        )

        recs = recommend(_inputs((campaign,), terms, organic))

        leak = next(rec for rec in recs if rec.rule == "brand_leak")
        assert leak.action == 'Add "example" as a negative keyword'
        assert [step.copyValue for step in leak.steps or [] if step.copyValue] == ["Generic", negatives]

    def test_brand_leaking_in_several_campaigns_gets_one_shared_negative_list(self) -> None:
        campaigns = (
            _campaign(id="a", name="Alpha", cost=2000, conversions=20),
            _campaign(id="b", name="Beta", cost=2000, conversions=20),
            _campaign(id="pmax", name="PMax", channel_type="PERFORMANCE_MAX", cost=1000, conversions=10),
            _campaign(id="brand", name="Brand"),
        )
        terms = (
            _term("example", "brand", cost=200, conversions=5, clicks=100),
            _term("example pricing", "a", cost=300, conversions=1),
            _term("product analytics", "a", cost=1700, conversions=19),
            _term("example login", "b", cost=500, conversions=1),
            _term("session replay", "b", cost=1500, conversions=19),
            _term("example", "pmax", cost=200, conversions=1),
            _term("project planning software", "pmax", cost=800, conversions=9),
        )

        leaks = [rec for rec in recommend(_inputs(campaigns, terms)) if rec.rule == "brand_leak"]

        assert sorted((rec.level, rec.subject, rec.action) for rec in leaks) == [
            ("account", "2 non-brand campaigns", 'Add "example" to a shared negative keyword list'),
            ("campaign", "PMax", 'Add a brand exclusion for "example"'),
        ]
        shared = next(rec for rec in leaks if rec.level == "account")
        assert [step.copyValue for step in shared.steps or [] if step.copyValue] == ['"example"', "Beta\nAlpha"]
        assert (shared.identity.campaign_id, shared.identity.subject) == ("", "example")
        assert (shared.impact, shared.impactType) == (760, "estimated")
        validate_identity(shared.identity)

    @parameterized.expand(
        [
            ("no_brand_campaign_saves_all_of_it", None, 300, "measured", "without an ad."),
            ("brand_campaign_pays_for_the_clicks", 2.0, 280, "estimated", "at a lower cost."),
            ("brand_campaign_pays_more_per_click", 40.0, None, "estimated", "without an ad."),
            ("paused_brand_campaign_serves_nothing", 2.0, 300, "measured", "without an ad.", "PAUSED"),
            ("brand_campaign_blocks_its_brand_search", 2.0, 300, "measured", "without an ad.", "ELIGIBLE", True),
        ]
    )
    def test_brand_leak_saving_leaves_out_what_the_brand_campaign_pays_for_the_same_clicks(
        self,
        _name: str,
        brand_cpc: float | None,
        impact: int | None,
        impact_type: str,
        reason_end: str,
        brand_status: str = "ELIGIBLE",
        brand_blocks_search: bool = False,
    ) -> None:
        campaigns: tuple[CampaignStats, ...] = (_campaign(id="generic", name="Generic", cost=2000, conversions=20),)
        terms: tuple[SearchTermStats, ...] = (
            _term("example pricing", "generic", cost=300, conversions=1, clicks=10),
            _term("product analytics", "generic", cost=1700, conversions=19),
        )
        if brand_cpc is not None:
            campaigns += (_campaign(id="brand", name="Brand", primary_status=brand_status),)
            terms += (_term("example", "brand", cost=100 * brand_cpc, conversions=5, clicks=100),)

        excluded = frozenset({ExcludedSearch(term="example", campaign_id="brand")} if brand_blocks_search else ())
        inputs = replace(_inputs(campaigns, terms), excluded_searches=excluded)

        leaks = [rec for rec in recommend(inputs) if rec.rule == "brand_leak"]

        assert [(rec.subject, rec.impact, rec.impactType) for rec in leaks] == [("Generic", impact, impact_type)]
        assert leaks[0].reason.endswith(reason_end)

    @parameterized.expand(
        [
            ("negated_in_both", ("EXCLUDED", "EXCLUDED"), "NONE", ["brand_negative"]),
            ("one_campaign_still_serves_it", ("EXCLUDED", "NONE"), "NONE", [None]),
            ("added_then_excluded_counts", ("EXCLUDED", "ADDED_EXCLUDED"), "NONE", ["brand_negative"]),
            ("misspelling_negated_too", ("EXCLUDED", "EXCLUDED"), "EXCLUDED", ["brand_negative"]),
            ("single_campaign_negated", ("EXCLUDED", None), "NONE", ["brand_negative"]),
        ]
    )
    def test_brand_leak_is_applied_once_the_brand_is_negated_in_every_leaking_campaign(
        self, _name: str, statuses: tuple[str, str | None], misspelling_status: str, expected: list[str | None]
    ) -> None:
        campaigns = (
            _campaign(id="a", name="Alpha", cost=2000, conversions=20),
            _campaign(id="b", name="Beta", cost=2000, conversions=20),
        )
        terms: tuple[SearchTermStats, ...] = (
            replace(_term("example pricing", "a", cost=300, conversions=1), status=statuses[0]),
            replace(_term("exampel", "a", cost=20, conversions=0), status=misspelling_status),
            _term("product analytics", "a", cost=1700, conversions=19),
            _term("session replay", "b", cost=1500, conversions=19),
        )
        if statuses[1] is not None:
            terms += (replace(_term("example login", "b", cost=500, conversions=1), status=statuses[1]),)
        excluded = frozenset(
            ExcludedSearch(term=term.term, campaign_id=term.campaign_id) for term in terms if "EXCLUDED" in term.status
        )

        recs = recommend(replace(_inputs(campaigns, terms), excluded_searches=excluded))

        leaks = [rec for rec in recs if rec.rule == "brand_leak"]
        assert [rec.detectedChange for rec in leaks] == expected
        assert len(apply_resolutions(recs, {}, include_resolved=False)) == len(recs) - (expected != [None])

    def test_review_campaign_steps_start_with_the_searches_that_waste_spend(self) -> None:
        good = _campaign(id="c1", name="Good", cost=1000, conversions=10)
        costly = _campaign(id="c2", name="Costly", cost=2000, conversions=2)
        terms = (
            _term("product analytics", "c1", cost=1000, conversions=10),
            _term("drain small", "c2", cost=300, conversions=0),
            _term("drain big", "c2", cost=400, conversions=0),
            _term("drain too small", "c2", cost=20, conversions=0),
            replace(_term("already a keyword", "c2", cost=500, conversions=0), status="ADDED"),
            _term("example login", "c2", cost=600, conversions=0),
            _term("cheap keeper", "c2", cost=50, conversions=1),
            _term("cheap but excluded", "c2", cost=40, conversions=1),
            _term("costly converter", "c2", cost=300, conversions=1),
        )
        inputs = replace(
            _inputs((good, costly), terms),
            excluded_searches=frozenset({ExcludedSearch(term="cheap but excluded", campaign_id="c2")}),
        )

        review = next(rec for rec in recommend(inputs) if rec.rule == "review_campaign")

        steps = review.steps or []
        assert review.subject == "Costly"
        assert [step.copyValue for step in steps if step.copyValue] == ["Costly", "[drain big]\n[drain small]"]
        assert '"cheap keeper"' in steps[2].text
        assert "costly converter" not in steps[2].text and "cheap but excluded" not in steps[2].text
        assert all(step.linkText and step.linkText in step.text for step in steps if step.url)
        floor = replace(LOW_DATA_SETTINGS, min_campaign_conversions=3)
        assert not [rec for rec in recommend(replace(inputs, settings=floor)) if rec.rule == "review_campaign"]

    @parameterized.expand(
        [
            ("near_top_3_with_known_page", 8.0, True, "striking_distance", "https://example.com/funnels"),
            (
                "near_top_3_without_page_table",
                8.0,
                False,
                "striking_distance",
                f"{SEARCH_CONSOLE_PERFORMANCE_URL}?resource_id=sc-domain%3Aexample.com",
            ),
            (
                "several_properties_open_the_last_one_viewed",
                8.0,
                False,
                "striking_distance",
                SEARCH_CONSOLE_URL,
                ("sc-domain:example.com", "https://example.com/"),
            ),
            ("ranks_beyond_page_one", 30.0, True, "content_gap", "https://example.com/funnels"),
            ("does_not_rank", None, True, "content_gap", None),
        ]
    )
    def test_organic_steps_start_from_the_page_that_ranks(
        self,
        _name: str,
        position: float | None,
        has_pages: bool,
        rule: str,
        first_url: str | None,
        site_urls: tuple[str, ...] = ("sc-domain:example.com",),
    ) -> None:
        terms = (
            _term("funnel analysis", "c1", cost=100, conversions=5),
            _term("session replay", "c1", cost=900, conversions=5),
        )
        organic = (
            (OrganicQueryStats(query="funnel analysis", clicks=20, impressions=2000, position=position),)
            if position
            else ()
        )
        pages = (
            RankingPage(query="funnel analysis", page="https://example.com/blog", impressions=300),
            RankingPage(query="funnel analysis", page="https://example.com/funnels", impressions=1700),
        )

        inputs = _inputs((_campaign(),), terms, organic, ranking_pages=pages if has_pages else ())
        recs = recommend(replace(inputs, site_urls=site_urls))

        organic_recs = [rec for rec in recs if rec.subject == "funnel analysis" and rec.rule == rule]
        assert len(organic_recs) == 1
        steps = organic_recs[0].steps or []
        assert steps[0].url == first_url
        if first_url is None:
            assert steps[0].text.startswith("Create a page")
        assert all(step.linkText and step.linkText in step.text for step in steps if step.url)

    @parameterized.expand(
        [
            ("page_two_is_only_striking_distance", 15.0, 2000, {"striking_distance"}),
            ("page_two_with_few_impressions_is_a_content_gap", 15.0, 20, {"content_gap"}),
            ("page_one_with_few_impressions_is_neither", 8.0, 20, set()),
        ]
    )
    def test_a_ranking_search_gets_one_organic_rule(
        self, _name: str, position: float, impressions: float, expected: set[str]
    ) -> None:
        terms = (
            _term("funnel analysis", "c1", cost=100, conversions=5),
            _term("session replay", "c1", cost=900, conversions=5),
        )
        organic = (OrganicQueryStats(query="funnel analysis", clicks=1, impressions=impressions, position=position),)

        recs = recommend(_inputs((_campaign(),), terms, organic))

        organic_recs = [rec for rec in recs if rec.rule in ("content_gap", "striking_distance")]
        assert {rec.rule for rec in organic_recs if rec.subject == "funnel analysis"} == expected
        assert all(rec.identity.customer_id == rec.identity.campaign_id == "" for rec in organic_recs)
        other_account = recommend(replace(_inputs((_campaign(),), terms, organic), customer_id="9876543210"))
        merged = [
            rec.rule for rec in dedupe_account_agnostic_rules(recs + other_account) if rec.subject == "funnel analysis"
        ]
        assert sorted(merged) == sorted(expected)
        assert all(rec.cpa is None for rec in recs if rec.rule == "striking_distance")

    def test_content_gap_impact_is_the_ad_spend_a_top_3_page_replaces(self) -> None:
        terms = (
            _term("funnel analysis", "c1", cost=300, conversions=5, clicks=60, impressions=200),
            _term("cohort analysis", "c1", cost=300, conversions=5, clicks=60, impressions=1000),
            _term("session replay", "c1", cost=400, conversions=0),
        )

        gaps = {
            rec.subject: (rec.impact, rec.impactDirection, rec.impactType)
            for rec in recommend(_inputs((_campaign(),), terms))
            if rec.rule == "content_gap"
        }

        assert gaps == {
            "funnel analysis": (150, "gain", "estimated"),
            "cohort analysis": (300, "gain", "estimated"),
        }

    @parameterized.expand(
        [
            ("brand_campaign_serves_it_too", 1000, [("example", 1000)]),
            ("only_the_leaking_campaign_serves_it", 0, []),
        ]
    )
    def test_brand_overlap_leaves_out_the_spend_a_brand_leak_already_covers(
        self, _name: str, brand_campaign_cost: float, expected: list[tuple[str, int]]
    ) -> None:
        campaigns: tuple[CampaignStats, ...] = (_campaign(id="generic", name="Generic", cost=2000, conversions=20),)
        terms: tuple[SearchTermStats, ...] = (
            _term("example", "generic", cost=400, conversions=1),
            _term("product analytics", "generic", cost=1600, conversions=19),
        )
        if brand_campaign_cost:
            campaigns += (_campaign(id="brand", name="Brand"),)
            terms += (
                replace(
                    _term("example", "brand", cost=brand_campaign_cost, conversions=5), absolute_top_percentage=0.95
                ),
            )
        organic = (OrganicQueryStats(query="example", clicks=500, impressions=1000, position=1.0),)

        recs = recommend(_inputs(campaigns, terms, organic))

        assert [rec.subject for rec in recs if rec.rule == "brand_leak"] == ["Generic"]
        assert [(rec.subject, rec.impact) for rec in recs if rec.rule == "brand_overlap"] == expected

    @parameterized.expand(
        [
            ("another_ad_often_shows_above", 0.6, "keep", "Keep the ad"),
            ("ad_owns_the_top_spot", 0.95, "save", "Test pausing"),
            ("top_spot_not_measured", None, "save", "Check whether other ads show above yours"),
            ("account_without_conversions", 0.6, "keep", "Keep the ad", 0),
        ]
    )
    def test_brand_overlap_keeps_the_ad_when_another_ad_shows_above(
        self, _name: str, absolute_top: float | None, direction: str, action_start: str, conversions: float = 5
    ) -> None:
        brand = _campaign(id="brand", name="Brand")
        terms = (
            replace(
                _term("example", "brand", cost=1000, conversions=conversions), absolute_top_percentage=absolute_top
            ),
            _term("analytics", "brand", cost=100, conversions=conversions),
        )
        organic = (OrganicQueryStats(query="example", clicks=500, impressions=1000, position=1.0),)

        overlap = [rec for rec in recommend(_inputs((brand,), terms, organic)) if rec.rule == "brand_overlap"]

        assert [(rec.subject, rec.impactDirection) for rec in overlap] == [("example", direction)]
        assert overlap[0].action.startswith(action_start)
        assert overlap[0].cpa is None

    @parameterized.expand(
        [
            ("variant_of_a_search_that_converts_cheaply", "funnel tracking tool", "Search"),
            ("adds_a_word_that_converts_only_in_another_search", "funnel tracking session", None),
            ("goes_to_the_campaign_of_the_search_it_varies", "llm tracking tool", "Replay"),
            ("one_word_never_converted", "funnel spy", None),
            ("only_generic_words", "free online tool", None),
            ("single_word_that_converts", "funnel", None),
            ("single_word_ranking_on_a_landing_page", "funnel", None, "https://example.com/replay"),
            ("ranks_on_a_landing_page_of_the_ads", "funnel spy", "Replay", "https://www.example.com/replay/"),
            ("landing_page_of_a_paused_campaign", "funnel spy", None, "https://example.com/replay", None, "PAUSED"),
            (
                "landing_page_of_a_campaign_up_for_review",
                "funnel spy",
                None,
                "https://example.com/replay",
                None,
                "ELIGIBLE",
                1,
            ),
            (
                "landing_page_with_click_tags",
                "funnel spy",
                "Replay",
                "https://example.com/replay?utm_source=google&gad_source=1&gclid=abc",
            ),
            ("same_path_with_a_different_page_parameter", "funnel spy", None, "https://example.com/replay?id=200"),
            ("page_parameter_in_a_different_case", "funnel spy", None, "https://example.com/replay?id=ABC"),
            (
                "low_spend_landing_campaign_without_conversions",
                "funnel spy",
                "Replay",
                "https://example.com/replay",
                None,
                "ELIGIBLE",
                0,
                40,
            ),
            ("ranks_on_the_homepage_the_ads_link_to", "funnel spy", None, "https://example.com/"),
            ("ranks_on_a_page_no_ad_links_to", "funnel spy", None, "https://example.com/blog"),
            ("landing_page_query_without_a_converting_word", "crm spy", None, "https://example.com/replay"),
            ("already_a_keyword", "funnel analysis", None, None, "funnel analysis"),
        ]
    )
    def test_keyword_gap_takes_variants_of_converting_searches_or_queries_that_rank_on_a_landing_page(
        self,
        _name: str,
        query: str,
        expected_campaign: str | None,
        ranking_page: str | None = None,
        keyword: str | None = None,
        landing_status: str = "ELIGIBLE",
        landing_conversions: float = 10,
        landing_cost: float = 1000,
    ) -> None:
        campaigns = (
            _campaign(
                id="c2",
                name="Replay",
                primary_status=landing_status,
                conversions=landing_conversions,
                cost=landing_cost,
            ),
            _campaign(),
        )
        terms = (
            _term("funnel tracking", "c1", cost=100, conversions=10),
            _term("analysis software", "c1", cost=100, conversions=10),
            _term("spy", "c1", cost=1000, conversions=1),
            _term("session replay", "c2", cost=100, conversions=10),
            _term("llm tracking", "c2", cost=10, conversions=1),
        )
        organic = tuple(OrganicQueryStats(query=f"filler {i}", clicks=1, impressions=1, position=50) for i in range(30))
        organic += (OrganicQueryStats(query=query, clicks=1, impressions=5000, position=25),)
        pages = (RankingPage(query=query, page=ranking_page, impressions=5000),) if ranking_page else ()
        keywords = (
            (
                TermKeywordStats(
                    term="funnel tracking", campaign_id="c1", keyword=keyword, match_type="PHRASE", cost=100
                ),
            )
            if keyword
            else ()
        )
        ads = (
            Ad(
                ad_group_id="ag2",
                campaign_id="c2",
                texts=(),
                final_urls=("https://example.com/replay", "https://example.com/replay?id=abc", "https://example.com/"),
            ),
        )
        inputs = replace(_inputs(campaigns, terms, organic, keywords, pages), ads=ads)

        gaps = {
            rec.subject: (rec.campaign, rec.identity.customer_id, rec.identity.campaign_id)
            for rec in recommend(inputs)
            if rec.rule == "keyword_gap"
        }

        if expected_campaign is None:
            assert query not in gaps
        else:
            assert gaps[query] == (expected_campaign, "", "")

    def test_keyword_gap_cites_the_closest_variant_from_its_campaign(self) -> None:
        campaigns = (_campaign(id="c2", name="Replay"), _campaign())
        terms = (
            _term("tracking for llms", "c2", cost=50, conversions=5),
            _term("llm tracking", "c2", cost=10, conversions=1),
            _term("an llm tracking tool", "c1", cost=5, conversions=0.5),
        )
        organic = (OrganicQueryStats(query="llm tracking tool", clicks=1, impressions=5000, position=25),)

        gap = next(rec for rec in recommend(_inputs(campaigns, terms, organic)) if rec.rule == "keyword_gap")

        assert (gap.campaign, gap.reason.split("not bought. ")[1]) == (
            "Replay",
            'It is a variant of the search "llm tracking", which converts at or below its CPA benchmark.',
        )

    @parameterized.expand(
        [
            ("keyword_in_active_search_campaign", "SEARCH", "ENABLED", "keyword_added"),
            ("keyword_in_paused_campaign", "SEARCH", "PAUSED", None),
            ("keyword_in_display_campaign", "DISPLAY", "ENABLED", None),
        ]
    )
    def test_keyword_gap_is_applied_once_the_search_is_a_keyword(
        self, _name: str, channel_type: str, campaign_status: str, expected: str | None
    ) -> None:
        campaigns = (_campaign(),)
        terms = (_term("funnel tracking", "c1", cost=100, conversions=10),)
        organic = (OrganicQueryStats(query="funnel tracking tool", clicks=1, impressions=5000, position=25),)

        recs = recommend(
            _inputs(
                campaigns,
                terms,
                organic,
                # A campaign with no spend in the selected dates, so it is not among the campaigns above.
                keywords=(
                    Keyword(
                        text="funnel tracking tool",
                        campaign_id="new",
                        channel_type=channel_type,
                        campaign_status=campaign_status,
                    ),
                ),
            )
        )

        gap = next(rec for rec in recs if rec.rule == "keyword_gap")
        assert gap.detectedChange == expected

    @parameterized.expand(
        [
            (
                "disapproved_and_limited",
                (2, 1),
                (),
                "2 ads are disapproved and 1 ad is limited by Google policy, which cuts the campaign's reach.",
                [GENERIC_POLICY_FIX],
            ),
            (
                "only_limited",
                (0, 1),
                (),
                "1 ad is limited by Google policy, which cuts the campaign's reach.",
                [GENERIC_POLICY_FIX],
            ),
            (
                "only_another_campaigns_ads",
                None,
                (),
                "Some ads or asset groups are limited or disapproved by Google policy, which cuts the campaign's reach.",
                [GENERIC_POLICY_FIX],
            ),
            (
                "names_the_policy_and_text_of_each_ad",
                (1, 0),
                ((TRADEMARK, DESCRIPTIVE, ALCOHOL),),
                "1 ad is disapproved by Google policy, which cuts the campaign's reach.",
                [
                    'The ad "Ad 0" breaks the policy "Trademarks in ad text" (flagged text: "Acme", "Acme Pro") '
                    'and is limited by the policy "Alcohol".'
                ],
            ),
            (
                "only_informational_findings",
                (0, 1),
                ((DESCRIPTIVE,),),
                "1 ad is limited by Google policy, which cuts the campaign's reach.",
                [GENERIC_POLICY_FIX],
            ),
            (
                "headline_shared_with_an_ad_beyond_the_shown_ones",
                (4, 0),
                tuple((TRADEMARK,) for _ in range(4)),
                "4 ads are disapproved by Google policy, which cuts the campaign's reach.",
                [
                    'The ad "Acme Analytics" with ID 0 breaks the policy "Trademarks in ad text" '
                    '(flagged text: "Acme", "Acme Pro").',
                    *(
                        f'The ad "Ad {i}" breaks the policy "Trademarks in ad text" (flagged text: "Acme", "Acme Pro").'
                        for i in (1, 2)
                    ),
                    "Filter Ads by the status Disapproved or Eligible (limited) to find 1 more ad. "
                    "Hover the status of each ad to see which policy it breaks.",
                ],
                ("Acme Analytics", "Ad 1", "Ad 2", "Acme Analytics"),
                ["0", "Ad 1", "Ad 2"],
            ),
            (
                "more_ads_than_shown_including_ads_without_findings",
                (4, 1),
                tuple((TRADEMARK,) for _ in range(4)),
                "4 ads are disapproved and 1 ad is limited by Google policy, which cuts the campaign's reach.",
                [
                    *(
                        f'The ad "Ad {i}" breaks the policy "Trademarks in ad text" (flagged text: "Acme", "Acme Pro").'
                        for i in range(3)
                    ),
                    "Filter Ads by the status Disapproved or Eligible (limited) to find 2 more ads. "
                    "Hover the status of each ad to see which policy it breaks.",
                ],
            ),
        ]
    )
    def test_policy_limited_counts_affected_ads_and_links_to_the_fix(
        self,
        _name: str,
        totals: tuple[int, int] | None,
        topics_by_ad: tuple[tuple[PolicyTopic, ...], ...],
        expected_reason: str,
        expected_fixes: list[str],
        headlines: tuple[str, ...] | None = None,
        expected_copy: list[str] | None = None,
    ) -> None:
        campaign = _campaign(status_reasons=("HAS_ADS_DISAPPROVED",))
        policy_ads: tuple[PolicyAds, ...] = (PolicyAds(campaign_id="other", disapproved=3, limited=0),)
        if totals:
            policy_ads += (PolicyAds(campaign_id="c1", disapproved=totals[0], limited=totals[1]),)
        flagged_ads = (
            *(
                FlaggedAd(
                    campaign_id="c1",
                    ad_id=str(i),
                    headline=headlines[i] if headlines else f"Ad {i}",
                    policy_topics=topics,
                )
                for i, topics in enumerate(topics_by_ad)
            ),
            FlaggedAd(campaign_id="other", ad_id="9", headline="Other campaign", policy_topics=(TRADEMARK,)),
        )

        inputs = replace(_inputs((campaign,)), policy_ads=policy_ads, flagged_ads=flagged_ads)
        rec = next(rec for rec in recommend(inputs) if rec.rule == "policy_limited")

        assert rec.reason == expected_reason
        steps = rec.steps or []
        assert [step.text for step in steps[2:-2]] == expected_fixes
        assert [step.linkText for step in steps if step.url] == ["Campaigns", "Ads", "Policy manager"]
        assert all(step.linkText and step.linkText in step.text for step in steps if step.url)
        named = [fix for fix in expected_fixes if fix.startswith('The ad "')]
        assert [step.copyValue for step in steps if step.copyValue] == [
            "Search",
            *(expected_copy if expected_copy is not None else [f"Ad {i}" for i in range(len(named))]),
        ]

    @parameterized.expand(
        [
            (
                "brand_leak_comes_before_rank",
                "example",
                {
                    "brand_leak": (
                        'Add a brand exclusion for "example"',
                        ["PMax", "example"],
                        ["Campaigns", "search terms"],
                    ),
                },
            ),
            ("lone_campaign_has_no_benchmark", "task tracker", {}),
            (
                "rank_below_another_performance_max_campaign",
                "task tracker",
                {
                    "scale_campaign": (
                        "Raise the target CPA or improve its asset groups",
                        ["PMax"],
                        ["Campaigns", "Asset groups"],
                    ),
                },
                10,
                None,
                3000,
            ),
            (
                "rank_beside_a_performance_max_campaign_without_conversions",
                "task tracker",
                {
                    "scale_campaign": (
                        "Raise the target CPA or improve its asset groups",
                        ["PMax"],
                        ["Campaigns", "Asset groups"],
                    ),
                },
                10,
                None,
                1000,
                0,
            ),
            (
                "rank_below_the_account_cpa",
                "task tracker",
                {
                    "scale_campaign": (
                        "Raise the target CPA or improve its asset groups",
                        ["PMax"],
                        ["Campaigns", "Asset groups"],
                    ),
                },
                10,
                2000,
            ),
            ("rank_above_the_account_cpa", "task tracker", {}, 10, 300),
            ("rank_with_too_few_conversions", "task tracker", {}, 4),
            (
                "rank_after_extra_spend_that_cost_too_much",
                "task tracker",
                {},
                10,
                None,
                3000,
                20,
                SpendChange(
                    days=30, previous_cost=500, previous_conversions=36, current_cost=1000, current_conversions=40
                ),
            ),
            (
                "rank_at_the_minimum_conversions",
                "task tracker",
                {
                    "scale_campaign": (
                        "Raise the target CPA or improve its asset groups",
                        ["PMax"],
                        ["Campaigns", "Asset groups"],
                    ),
                },
                5,
                5000,
            ),
        ]
    )
    def test_performance_max_gets_brand_exclusion_or_rank_advice(
        self,
        _name: str,
        top_term: str,
        expected: dict[str, tuple[str, list[str], list[str]]],
        conversions: float = 10,
        search_cost: float | None = None,
        peer_cost: float | None = None,
        peer_conversions: float = 20,
        spend_change: SpendChange | None = None,
    ) -> None:
        pmax = _campaign(
            id="pmax",
            name="PMax",
            channel_type="PERFORMANCE_MAX",
            status_reasons=("HAS_ASSET_GROUPS_LIMITED_BY_POLICY",),
            lost_to_rank=0.6,
            conversions=conversions,
            spend_change=spend_change,
        )
        search = () if search_cost is None else (_campaign(cost=search_cost),)
        peer = (
            ()
            if peer_cost is None
            else (
                _campaign(
                    id="pmax2",
                    name="PMax 2",
                    channel_type="PERFORMANCE_MAX",
                    cost=peer_cost,
                    conversions=peer_conversions,
                ),
            )
        )
        terms = (
            _term(top_term, "pmax", cost=300, conversions=conversions / 5),
            _term("project planning software", "pmax", cost=700, conversions=conversions * 4 / 5),
        )

        recs = [
            rec
            for rec in recommend(
                _inputs((pmax, *search, *peer), terms, settings=replace(FLOORS, min_campaign_conversions=5))
            )
            if rec.level == "campaign" and rec.identity.campaign_id == "pmax"
        ]

        assert {
            rec.rule.value: (
                rec.action,
                [step.copyValue for step in rec.steps or [] if step.copyValue],
                [step.linkText for step in rec.steps or [] if step.linkText],
            )
            for rec in recs
        } == {
            **expected,
            "policy_limited": (
                "Fix or appeal the policy issues in this campaign",
                ["PMax"],
                ["Campaigns", "Asset groups", "Policy manager"],
            ),
        }
        assert [rec.rule.value for rec in recs if rec.cpa] == [rule for rule in expected if rule == "scale_campaign"]

    @parameterized.expand(
        [
            (
                "broad",
                "BROAD",
                'Add it as a negative, or change the keyword "website traffic" from broad to exact match',
                [
                    ("Search", "campaigns"),
                    ("[spy website traffic]", "keywords/negative"),
                    ("website traffic", "keywords"),
                ],
            ),
            (
                "phrase_enum_number",
                "3",
                'Add it as a negative, or change the keyword "website traffic" from phrase to exact match',
                [
                    ("Search", "campaigns"),
                    ("[spy website traffic]", "keywords/negative"),
                    ("website traffic", "keywords"),
                ],
            ),
            (
                "exact",
                "EXACT",
                'Review the keyword "website traffic" (exact match) and its landing page, or pause it',
                [("Search", "campaigns"), ("website traffic", "keywords")],
            ),
        ]
    )
    def test_spend_without_conversions_names_the_keyword_that_matched(
        self, _name: str, match_type: str, expected: str, expected_copy: list[tuple[str, str]]
    ) -> None:
        terms = (
            _term("spy website traffic", "c1", cost=500, conversions=0),
            _term("product analytics", "c1", cost=500, conversions=10),
        )
        keywords = (
            TermKeywordStats(
                term="spy website traffic", campaign_id="c1", keyword="website traffic", match_type=match_type, cost=400
            ),
            TermKeywordStats(
                term="spy website traffic", campaign_id="c1", keyword="traffic", match_type="BROAD", cost=100
            ),
            TermKeywordStats(term="spy website traffic", campaign_id="c2", keyword="spy", match_type="BROAD", cost=900),
        )

        recs = [
            rec
            for rec in recommend(_inputs((_campaign(),), terms, term_keywords=keywords))
            if rec.rule == "spend_without_conversions"
        ]

        assert [(rec.action, rec.campaign, rec.identity.campaign_id) for rec in recs] == [(expected, "Search", "")]
        assert [
            (step.copyValue, (step.url or "").removeprefix("https://ads.google.com/aw/"))
            for step in recs[0].steps or []
            if step.copyValue
        ] == expected_copy
        assert all(step.linkText and step.linkText in step.text for step in recs[0].steps or [] if step.url)

    @parameterized.expand(
        [
            (
                "unrelated_to_copy_and_keyword",
                COPY,
                10,
                "analytics",
                ["crm for dentist", "analytics pricing"],
                'None of the main words in this search appear in the ads that showed on it or in the keyword "analytics".',
            ),
            (
                "unrelated_to_copy_without_keyword_data",
                COPY,
                10,
                None,
                ["crm for dentist", "analytics pricing"],
                "None of the main words in this search appear in the ads that showed on it.",
            ),
            ("ad_table_not_synced", (), 10, "analytics", ["analytics pricing", "crm for dentist"], None),
            ("too_few_clicks", COPY, 3, "analytics", ["analytics pricing", "crm for dentist"], None),
            (
                "copy_mentions_the_plural",
                ("CRM for dentists",),
                10,
                None,
                ["analytics pricing", "crm for dentist"],
                None,
            ),
            ("keyword_mentions_it", COPY, 10, "dental crm", ["analytics pricing", "crm for dentist"], None),
            (
                "keyword_insertion_without_keyword_data",
                ("{KeyWord:Product analytics}",),
                10,
                None,
                ["analytics pricing", "crm for dentist"],
                None,
            ),
            (
                "another_ad_group_that_showed_mentions_it",
                COPY,
                10,
                None,
                ["analytics pricing", "crm for dentist"],
                None,
                ("CRM for dentists",),
            ),
        ]
    )
    def test_spend_without_conversions_ranks_searches_unrelated_to_the_ads_first(
        self,
        _name: str,
        copy: tuple[str, ...],
        clicks: float,
        keyword: str | None,
        expected_order: list[str],
        expected_reason_end: str | None,
        other_group_copy: tuple[str, ...] | None = None,
    ) -> None:
        terms = (
            replace(_term("crm for dentist", "c1", cost=240, conversions=0, clicks=clicks), ad_group_ids=("ag1",)),
            replace(_term("crm for dentist", "c2", cost=10, conversions=0, clicks=0), ad_group_ids=("ag2",)),
            replace(_term("analytics pricing", "c1", cost=400, conversions=0), ad_group_ids=("ag1",)),
            replace(_term("product analytics", "c1", cost=350, conversions=10), ad_group_ids=("ag1",)),
        )
        keywords = (
            (TermKeywordStats(term="crm for dentist", campaign_id="c1", keyword=keyword, match_type="BROAD", cost=250),)
            if keyword
            else ()
        )
        ads = (
            (
                Ad(ad_group_id="ag1", campaign_id="c1", texts=copy, final_urls=()),
                Ad(ad_group_id="ag2", campaign_id="c2", texts=other_group_copy or copy, final_urls=()),
            )
            if copy
            else ()
        )

        recs = [
            rec
            for rec in recommend(replace(_inputs((_campaign(),), terms, term_keywords=keywords), ads=ads))
            if rec.rule == "spend_without_conversions"
        ]

        assert [rec.subject for rec in recs] == expected_order
        unrelated = next(rec for rec in recs if rec.subject == "crm for dentist")
        if expected_reason_end:
            assert unrelated.reason.endswith(f"with no conversions. {expected_reason_end}")
        else:
            assert unrelated.reason.endswith("with no conversions")

    def test_unrelated_searches_go_first_only_among_the_costliest_wasted_searches(self) -> None:
        unrelated = tuple(
            replace(_term(f"dentist {i}", "c1", cost=210 + i, conversions=0), ad_group_ids=("ag1",))
            for i in range(PER_RULE_LIMIT)
        )
        terms = (
            *unrelated,
            replace(_term("analytics pricing", "c1", cost=3000, conversions=0), ad_group_ids=("ag1",)),
            replace(_term("product analytics", "c1", cost=350, conversions=10), ad_group_ids=("ag1",)),
        )
        ads = (Ad(ad_group_id="ag1", campaign_id="c1", texts=COPY, final_urls=()),)

        recs = [
            rec.subject
            for rec in apply_resolutions(
                recommend(replace(_inputs((_campaign(),), terms), ads=ads)), {}, include_resolved=False
            )
            if rec.rule == "spend_without_conversions"
        ]

        assert len(recs) == PER_RULE_LIMIT
        assert recs[-1] == "analytics pricing"

    @parameterized.expand(
        [
            ("serving", "ELIGIBLE", ("NONE",), [None], 1),
            ("paused", "PAUSED", ("NONE",), [], 0),
            ("removed", "REMOVED", ("NONE",), [], 0),
            ("already_a_keyword", "ELIGIBLE", ("ADDED",), [], 0),
            ("now_a_negative", "ELIGIBLE", ("EXCLUDED",), ["negative_keyword"], 0),
            ("keyword_and_negative", "ELIGIBLE", ("ADDED_EXCLUDED",), ["negative_keyword"], 0),
            ("negative_in_one_of_two_campaigns", "ELIGIBLE", ("EXCLUDED", "NONE"), [None], 1),
            ("keyword_and_negative_in_one_of_two_campaigns", "ELIGIBLE", ("ADDED_EXCLUDED", "NONE"), [None], 1),
        ]
    )
    def test_spend_without_conversions_needs_a_serving_campaign_and_detects_negatives(
        self,
        _name: str,
        campaign_status: str,
        term_statuses: tuple[str, ...],
        expected_changes: list[str | None],
        expected_unresolved: int,
    ) -> None:
        campaigns = (_campaign(primary_status=campaign_status), _campaign(id="c2", name="Other"))
        terms = (
            *(
                replace(_term("free analytics template", campaign_id, cost=500, conversions=0), status=status)
                for campaign_id, status in zip(("c1", "c2"), term_statuses)
            ),
            _term("product analytics", "c2", cost=500, conversions=10),
        )

        excluded = frozenset(
            ExcludedSearch(term="free analytics template", campaign_id=campaign_id)
            for campaign_id, status in zip(("c1", "c2"), term_statuses)
            if "EXCLUDED" in status
        )
        inputs = replace(_inputs(campaigns, terms), excluded_searches=excluded)

        rows = [rec for rec in recommend(inputs) if rec.rule == "spend_without_conversions"]

        assert [rec.detectedChange for rec in rows] == expected_changes
        assert len(apply_resolutions(rows, {}, include_resolved=False)) == expected_unresolved
        # Spend in a campaign that already blocks the search can't be saved, and that campaign needs no new negative.
        serving = [name for name, status in zip(("Search", "Other"), term_statuses) if "EXCLUDED" not in status]
        assert [(rec.campaign, rec.reason.split(" (")[0]) for rec in rows] == [
            (serving[0] if serving else "Search", f"Spent ${500 * max(len(serving), 1):,}")
        ] * len(rows)
        assert apply_resolutions(rows, {}, include_resolved=True) == rows

    def test_clicks_from_a_campaign_that_now_excludes_a_search_still_make_it_navigational(self) -> None:
        campaigns = (_campaign(), _campaign(id="c2", name="Other"))
        terms = (
            _term("trackly", "c1", cost=500, conversions=0, clicks=30),
            _term("trackly", "c2", cost=500, conversions=0, clicks=5),
            _term("product analytics", "c2", cost=500, conversions=10),
        )
        organic = (OrganicQueryStats(query="trackly", clicks=10, impressions=100, position=1),)
        inputs = replace(
            _inputs(campaigns, terms, organic),
            excluded_searches=frozenset({ExcludedSearch(term="trackly", campaign_id="c1")}),
        )

        assert [rec.subject for rec in recommend(inputs) if rec.rule == "spend_without_conversions"] == []

    def test_category_words_are_not_treated_as_competitors(self) -> None:
        terms = (
            _term("trackly logs", "c1", cost=500, conversions=0),
            _term("app analytics", "c1", cost=500, conversions=0),
            _term("product analytics", "c1", cost=500, conversions=10),
        )
        comparisons = ("trackly alternatives", "trackly vs zentrix", "analytics alternatives", "analytics vs bi")
        everyday = tuple(f"analytics report {i}" for i in range(60))
        organic = tuple(
            OrganicQueryStats(query=query, clicks=1, impressions=10, position=30)
            for query in (*comparisons, *everyday, "trackly", "analytics")
        )

        actions = {
            rec.subject: rec.action
            for rec in recommend(_inputs((_campaign(),), terms, organic))
            if rec.rule == "spend_without_conversions"
        }

        assert actions == {
            "trackly logs": "Competitor term: decide whether conquesting is worth it.",
            "app analytics": "Review the bid and landing page, or add it as a negative",
        }

    @parameterized.expand(
        [
            ("keyword_missing", {}, {}, True),
            (
                "set_in_the_account_suffix",
                {"account_final_url_suffix": "utm_source=google&utm_term={keyword}"},
                {},
                False,
            ),
            ("passed_under_another_name", {"account_final_url_suffix": "kw={keyword}"}, {}, True),
            ("set_in_the_account_template", {"account_tracking_url_template": "{lpurl}?utm_term={keyword}"}, {}, False),
            (
                "campaign_template_replaces_the_accounts",
                {"account_tracking_url_template": "{lpurl}?utm_term={keyword}"},
                {"tracking_url_template": "{lpurl}?utm_source=google"},
                True,
            ),
            ("set_on_every_search_campaign", {}, {"tracking_url_template": "{lpurl}?utm_term={keyword}"}, False),
            ("most_sessions_carry_it", {"sessions_with_keyword": 40}, {}, False),
            ("too_few_sessions", {"sessions": 20, "sessions_with_keyword": 0}, {}, False),
            ("no_search_campaign", {}, {"channel_type": "PERFORMANCE_MAX"}, False),
            ("search_campaign_paused", {}, {"primary_status": "PAUSED"}, False),
        ]
    )
    def test_keyword_tracking_needs_search_ads_sessions_without_utm_term(
        self, _name: str, tracking: dict[str, object], campaign: dict[str, object], expected: bool
    ) -> None:
        values: dict = {"sessions": 400, "sessions_with_keyword": 4, **tracking}
        inputs = replace(
            _inputs((_campaign(**campaign),)), account_name="Acme Ads", keyword_tracking=KeywordTracking(**values)
        )

        rows = [rec for rec in recommend(inputs) if rec.rule == "keyword_tracking"]

        assert [(rec.level, rec.subject, rec.reason[:4]) for rec in rows] == (
            [("account", "Acme Ads", "99% ")] if expected else []
        )
        if expected:
            assert [step.copyValue for step in rows[0].steps or [] if step.copyValue] == ["utm_term={keyword}"]
            assert [step.linkText for step in rows[0].steps or []] == ["Account settings", None, "Campaigns"]

    @parameterized.expand(
        [
            (
                "google_counts_six_times",
                {"google_conversions": 60.0},
                False,
                ("60 conversions in Generic, where your PostHog goals count 10", "Goals"),
            ),
            (
                "posthog_counts_none",
                {"google_conversions": 30.0, "conversions": 0.0},
                False,
                ("30 conversions in Generic, and your PostHog goals count none from them", "Account settings"),
            ),
            ("under_three_times", {"google_conversions": 25.0}, False, None),
            ("too_few_google_conversions", {"google_conversions": 18.0, "conversions": 0.0}, False, None),
            ("google_count_unknown", {}, False, None),
            ("not_search", {"google_conversions": 60.0, "channel_type": "PERFORMANCE_MAX"}, False, None),
            (
                "fractional_posthog_count",
                {"google_conversions": 60.0, "conversions": 0.4},
                False,
                ("60 conversions in Generic, and your PostHog goals count none from them", "Account settings"),
            ),
            ("under_five_percent_of_spend", {"google_conversions": 60.0, "cost": 40.0}, False, None),
            (
                "posthog_conversions_unmatched",
                {"google_conversions": 60.0},
                True,
                None,
            ),
        ]
    )
    def test_conversion_mismatch_needs_google_ads_to_count_far_more_than_posthog(
        self, _name: str, campaign: dict[str, object], unmatched: bool, expected: tuple[str, str] | None
    ) -> None:
        campaigns = (
            _campaign(id="c1", name="Generic", **campaign),
            _campaign(id="c2", name="Docs", cost=960.0, google_conversions=10.0),
        )

        rows = [
            rec
            for rec in recommend(
                replace(_inputs(campaigns), account_name="Acme Ads", posthog_conversions_unmatched=unmatched)
            )
            if rec.rule == "conversion_mismatch"
        ]

        assert [(rec.level, rec.subject, rec.reason.split(". ")[0], (rec.steps or [])[0].linkText) for rec in rows] == (
            [("account", "Acme Ads", f"Google Ads counts {expected[0]}", expected[1])] if expected else []
        )

    @parameterized.expand(
        [
            ("partners_cost_more", {"targets_search_partners": True}, (120.0, "estimated", 2)),
            (
                "partners_convert_almost_as_well",
                {"targets_search_partners": True, "search_partners_spend": NetworkSpend(cost=200, conversions=4)},
                None,
            ),
            (
                "partners_spend_little",
                {"targets_search_partners": True, "search_partners_spend": NetworkSpend(cost=40, conversions=0)},
                None,
            ),
            ("partners_off", {"targets_search_partners": False}, None),
            ("display_without_conversions", {"targets_display": True}, (200.0, "measured", 2)),
            (
                "display_below_the_cost_of_one_conversion",
                {"targets_display": True, "display_spend": NetworkSpend(cost=55, conversions=0)},
                None,
            ),
            (
                "partners_and_display",
                {"targets_search_partners": True, "targets_display": True},
                (320.0, "estimated", 2),
            ),
            (
                "too_few_google_search_conversions",
                {"targets_search_partners": True, "google_search_spend": NetworkSpend(cost=400, conversions=10)},
                None,
            ),
            ("presence_or_interest", {"positive_geo_target_type": "PRESENCE_OR_INTEREST"}, (None, "measured", 2)),
            (
                "partners_and_presence_or_interest",
                {"targets_search_partners": True, "positive_geo_target_type": "PRESENCE_OR_INTEREST"},
                (120.0, "estimated", 3),
            ),
            ("paused", {"positive_geo_target_type": "PRESENCE_OR_INTEREST", "primary_status": "PAUSED"}, None),
            (
                "not_search",
                {"positive_geo_target_type": "PRESENCE_OR_INTEREST", "channel_type": "PERFORMANCE_MAX"},
                None,
            ),
        ]
    )
    def test_search_settings_flag_defaults_that_spend_outside_google_search(
        self, _name: str, settings: dict[str, object], expected: tuple[float | None, str, int] | None
    ) -> None:
        campaign = _campaign(
            **{
                "google_search_spend": NetworkSpend(cost=800, conversions=20),
                "search_partners_spend": NetworkSpend(cost=200, conversions=2),
                "display_spend": NetworkSpend(cost=200, conversions=0),
                **settings,
            }
        )

        rows = [rec for rec in recommend(_inputs((campaign,), settings=FLOORS)) if rec.rule == "search_settings"]

        assert [(rec.subject, rec.impact, rec.impactType, len(rec.steps or [])) for rec in rows] == (
            [("Search", *expected)] if expected else []
        )

    @parameterized.expand(
        [
            ("no_ads", (), 200.0, 0.0, {}, {}, ("Add a responsive search ad", 2)),
            ("one_strong_ad", ("GOOD",), 200.0, 1500.0, {}, {}, ("Add a second responsive search ad", 2)),
            (
                "one_weak_ad",
                ("AVERAGE",),
                200.0,
                1500.0,
                {},
                {},
                ("Add a second responsive search ad and improve ad strength", 3),
            ),
            ("two_weak_ads", ("POOR", "AVERAGE"), 200.0, 1500.0, {}, {}, ("Improve ad strength", 2)),
            ("two_ads_one_strong", ("POOR", "EXCELLENT"), 200.0, 1500.0, {}, {}, None),
            ("two_strong_ads", ("GOOD", "EXCELLENT"), 200.0, 1500.0, {}, {}, None),
            ("two_ads_not_rated_yet", ("PENDING", "PENDING"), 200.0, 1500.0, {}, {}, None),
            ("too_few_impressions_to_test", ("AVERAGE",), 200.0, 900.0, {}, {}, None),
            ("no_ads_with_few_impressions", (), 200.0, 900.0, {}, {}, ("Add a responsive search ad", 2)),
            ("under_one_percent_of_spend", (), 9.0, 1500.0, {}, {}, None),
            ("paused_campaign", (), 200.0, 1500.0, {"primary_status": "PAUSED"}, {}, None),
            ("not_search", (), 200.0, 1500.0, {"channel_type": "PERFORMANCE_MAX"}, {}, None),
            (
                "strong_ads_with_low_expected_ctr",
                ("GOOD", "EXCELLENT"),
                200.0,
                1500.0,
                {},
                {"below_average_ctr_keywords": ("crm", "crm software")},
                ("Write headlines for its low-CTR keywords", 2),
            ),
            (
                "low_ad_relevance_with_too_few_impressions_to_test",
                ("AVERAGE",),
                200.0,
                900.0,
                {},
                {"below_average_relevance_keywords": ("free crm",)},
                ("Match its ads to its low-relevance keywords", 2),
            ),
            (
                "second_ad_and_both_ratings",
                ("GOOD",),
                200.0,
                1500.0,
                {},
                {"below_average_ctr_keywords": ("crm",), "below_average_relevance_keywords": ("free crm",)},
                (
                    "Add a second responsive search ad, write headlines for its low-CTR keywords and match its ads to "
                    "its low-relevance keywords",
                    4,
                ),
            ),
            (
                "low_expected_ctr_under_one_percent_of_spend",
                ("GOOD", "GOOD"),
                9.0,
                1500.0,
                {},
                {"below_average_ctr_keywords": ("crm",)},
                None,
            ),
        ]
    )
    def test_ad_copy_asks_for_two_responsive_search_ads_rated_good_or_better(
        self,
        _name: str,
        strengths: tuple[str, ...],
        cost: float,
        impressions: float,
        campaign: dict[str, object],
        ratings: dict[str, tuple[str, ...]],
        expected: tuple[str, int] | None,
    ) -> None:
        ad_group = AdGroupAds(
            campaign_id="c1",
            ad_group_id="g1",
            name="Pricing",
            cost=cost,
            impressions=impressions,
            ad_strengths=strengths,
            below_average_ctr_keywords=ratings.get("below_average_ctr_keywords", ()),
            below_average_relevance_keywords=ratings.get("below_average_relevance_keywords", ()),
        )
        inputs = replace(_inputs((_campaign(**campaign),)), ad_groups=(ad_group,))

        rows = [rec for rec in recommend(inputs) if rec.rule == "ad_copy"]

        assert [(rec.level, rec.subject, rec.campaign, rec.action, len(rec.steps or [])) for rec in rows] == (
            [("ad_group", "Pricing", "Search", *expected)] if expected else []
        )
        for rec in rows:
            assert (rec.identity.campaign_id, rec.identity.subject) == ("c1", "g1")
            validate_identity(rec.identity)

    @parameterized.expand(
        [
            (
                "twice_the_rest_of_the_campaign",
                220.0,
                1.0,
                {},
                "Its cost per Google Ads conversion is $220, 2.2x the rest of its campaign ($100).",
            ),
            ("under_twice_the_rest_of_the_campaign", 190.0, 1.0, {}, None),
            (
                "under_one_conversion",
                250.0,
                0.5,
                {},
                "It spent $250 with 0.5 Google Ads conversions, 2.5x the cost per conversion of the rest of its "
                "campaign ($100).",
            ),
            ("rest_of_the_campaign_converts_too_little", 220.0, 1.0, {"rest_conversions": 14.0}, None),
            (
                "ad_group_target_cpa",
                120.0,
                1.0,
                {"ad_group_target_cpa": 50.0},
                "Its cost per Google Ads conversion is $120, 2.4x its target CPA ($50).",
            ),
            (
                "campaign_under_the_floor_with_a_target",
                120.0,
                1.0,
                {"ad_group_target_cpa": 50.0, "rest_conversions": 10.0},
                None,
            ),
            ("campaign_buys_brand_searches", 220.0, 1.0, {"brand_cost": 60.0}, None),
            ("campaign_already_up_for_review", 220.0, 1.0, {"campaign_target_cpa": 10.0}, None),
            ("under_one_percent_of_spend", 5.0, 0.0, {"ad_group_target_cpa": 1.0}, None),
            ("paused_campaign", 220.0, 1.0, {"primary_status": "PAUSED"}, None),
        ]
    )
    def test_review_ad_group_flags_twice_the_cost_per_conversion_of_its_campaign(
        self, _name: str, cost: float, conversions: float, setup: dict[str, float | str], expected: str | None
    ) -> None:
        rest_conversions = float(setup.get("rest_conversions", 20.0))
        target = setup.get("ad_group_target_cpa")
        ad_groups = (
            AdGroupAds(
                campaign_id="c1",
                ad_group_id="g1",
                name="Integrations",
                cost=cost,
                impressions=0,
                ad_strengths=("GOOD", "GOOD"),
                google_conversions=conversions,
                target_cpa=float(target) if target is not None else None,
            ),
            AdGroupAds(
                campaign_id="c1",
                ad_group_id="g2",
                name="Core",
                cost=rest_conversions * 100,
                impressions=0,
                ad_strengths=("GOOD", "GOOD"),
                google_conversions=rest_conversions,
            ),
        )
        campaign = _campaign(
            conversions=20.0,
            **({"primary_status": setup["primary_status"]} if "primary_status" in setup else {}),
            **({"target_cpa": setup["campaign_target_cpa"]} if "campaign_target_cpa" in setup else {}),
        )
        terms = (_term("example pricing", "c1", float(setup["brand_cost"]), 0),) if "brand_cost" in setup else ()
        inputs = replace(_inputs((campaign,), terms, settings=FLOORS), ad_groups=ad_groups)

        rows = [rec for rec in recommend(inputs) if rec.rule == "review_ad_group" and rec.subject == "Integrations"]

        assert [rec.reason for rec in rows] == ([expected] if expected else [])
        for rec in rows:
            assert (rec.identity.campaign_id, rec.identity.subject) == ("c1", "g1")
            validate_identity(rec.identity)

    @parameterized.expand(
        [
            (
                "lists_the_types",
                ("CAMPAIGN_BUDGET", "KEYWORD"),
                1000.0,
                "Google Ads applies 2 recommendation types without review: raise your budgets and add new keywords. "
                "These can add keywords, change bids or raise budgets",
            ),
            (
                "names_spend_types_first_and_counts_the_rest",
                ("CALLOUT_ASSET", "SITELINK_ASSET", "A", "B", "C", "KEYWORD"),
                1000.0,
                "Google Ads applies 6 recommendation types without review: add new keywords, callout asset, sitelink "
                "asset, a, b and 1 more.",
            ),
            (
                "assets_only_do_not_move_spend",
                ("SITELINK_ASSET",),
                1000.0,
                "Google Ads applies 1 recommendation type without review: sitelink asset. These change your ads "
                "without anyone checking them first.",
            ),
            ("nothing_auto_applied", (), 1000.0, None),
            ("account_without_spend", ("KEYWORD",), 0.0, None),
        ]
    )
    def test_auto_apply_lists_recommendation_types_applied_without_review(
        self, _name: str, types: tuple[str, ...], cost: float, expected: str | None
    ) -> None:
        inputs = replace(_inputs((_campaign(cost=cost),)), auto_applied_types=types)

        rows = [rec for rec in recommend(inputs) if rec.rule == "auto_apply"]

        assert [(rec.level, rec.reason.startswith(expected or "")) for rec in rows] == (
            [("account", True)] if expected else []
        )
        for rec in rows:
            validate_identity(rec.identity)

    @parameterized.expand(
        [
            (
                "enough_on_the_campaign",
                LinkedAssets(sitelinks=0, callouts=0),
                LinkedAssets(sitelinks=4, callouts=4),
                {},
                None,
            ),
            (
                "missing_callouts",
                LinkedAssets(sitelinks=0, callouts=0),
                LinkedAssets(sitelinks=6, callouts=0),
                {},
                (
                    "Add callouts",
                    "It has 0 callouts at the campaign or account level",
                    "Add callouts to the campaign, such as short selling points like a free trial or no credit card needed, until it has at least 4.",
                ),
            ),
            (
                "account_assets_cover_a_campaign_without_its_own",
                LinkedAssets(sitelinks=4, callouts=4),
                None,
                {},
                None,
            ),
            (
                "campaign_sitelinks_replace_the_account_ones",
                LinkedAssets(sitelinks=8, callouts=4),
                LinkedAssets(sitelinks=2, callouts=0),
                {},
                (
                    "Add sitelinks",
                    "It has 2 sitelinks at the campaign or account level",
                    "Add sitelinks to the campaign, such as links to pricing, docs or a signup page, until it has at least 4.",
                ),
            ),
            (
                "both_missing",
                LinkedAssets(sitelinks=0, callouts=1),
                None,
                {},
                (
                    "Add sitelinks and callouts",
                    "It has 0 sitelinks and 1 callout at the campaign or account level",
                    "Add at least 4 callouts to the campaign, such as short selling points like a free trial or no credit card needed. Callouts added to the campaign replace the ones linked to the account.",
                ),
            ),
            ("tables_not_synced", None, None, {}, None),
            ("paused_campaign", LinkedAssets(sitelinks=0, callouts=0), None, {"primary_status": "PAUSED"}, None),
            ("not_search", LinkedAssets(sitelinks=0, callouts=0), None, {"channel_type": "PERFORMANCE_MAX"}, None),
            ("under_one_percent_of_search_spend", LinkedAssets(sitelinks=0, callouts=0), None, {"cost": 5.0}, None),
        ]
    )
    def test_ad_assets_asks_for_four_sitelinks_and_four_callouts(
        self,
        _name: str,
        account: LinkedAssets | None,
        own: LinkedAssets | None,
        campaign: dict[str, object],
        expected: tuple[str, str, str] | None,
    ) -> None:
        big = _campaign(id="c2", name="Other", cost=1000.0)
        inputs = replace(
            _inputs((_campaign(**campaign), big)),
            account_assets=account,
            campaign_assets=(CampaignAssets(campaign_id="c1", assets=own),) if own else (),
        )

        rows = [rec for rec in recommend(inputs) if rec.rule == "ad_assets" and rec.subject == "Search"]

        assert [(rec.action, rec.reason.split(". ")[0], (rec.steps or [])[-1].text) for rec in rows] == (
            [expected] if expected else []
        )
        for rec in rows:
            assert rec.identity.campaign_id == "c1"
            validate_identity(rec.identity)

    @parameterized.expand(
        [
            ("exact_same_text", "free crm software", "EXACT", None, True),
            ("exact_other_text", "crm", "EXACT", None, False),
            ("phrase_inside_the_keyword", "crm software", "PHRASE", None, True),
            ("phrase_out_of_order", "software crm", "PHRASE", None, False),
            ("broad_words_in_any_order", "software free", "BROAD", None, True),
            ("broad_word_missing", "cheap crm", "BROAD", None, False),
            ("broad_match_modifier", "+free +crm", "BROAD", None, True),
            ("negative_on_the_same_ad_group", "free", "BROAD", "g1", True),
            ("negative_on_another_ad_group", "free", "BROAD", "g2", False),
        ]
    )
    def test_blocked_keywords_follow_negative_match_types(
        self, _name: str, negative: str, match_type: str, ad_group_id: str | None, blocked: bool
    ) -> None:
        inputs = replace(
            _inputs((_campaign(),)),
            active_keywords=(ActiveKeyword(campaign_id="c1", ad_group_id="g1", text="free crm software"),),
            negative_keywords=(
                NegativeKeyword(campaign_id="c1", ad_group_id=ad_group_id, text=negative, match_type=match_type),
            ),
        )

        rows = [rec for rec in recommend(inputs) if rec.rule == "blocked_keywords"]

        assert [rec.reason.split(",")[0] for rec in rows] == (
            [
                "1 enabled keyword is blocked for searches of its own text by a negative keyword in the same campaign "
                "or ad group"
            ]
            if blocked
            else []
        )
        for rec in rows:
            validate_identity(rec.identity)

    @parameterized.expand(
        [("paused_campaign", {"primary_status": "PAUSED"}), ("not_search", {"channel_type": "PERFORMANCE_MAX"})]
    )
    def test_blocked_keywords_skip_campaigns_that_do_not_serve_search_ads(
        self, _name: str, campaign: dict[str, object]
    ) -> None:
        inputs = replace(
            _inputs((_campaign(**campaign),)),
            active_keywords=(ActiveKeyword(campaign_id="c1", ad_group_id="g1", text="crm"),),
            negative_keywords=(NegativeKeyword(campaign_id="c1", ad_group_id=None, text="crm", match_type="EXACT"),),
        )

        assert [rec for rec in recommend(inputs) if rec.rule == "blocked_keywords"] == []

    @parameterized.expand(
        [
            (
                "customers_click_a_campaign",
                (CampaignVisits(campaign="search", visits=100, customer_visits=30),),
                (),
                "30% of Google Ads visits in the selected dates came from people who were already customers (30 of "
                "100). PostHog",
                300.0,
            ),
            (
                "brand_campaign_share",
                (CampaignVisits(campaign="search", visits=100, customer_visits=40),),
                (_term("example login", "c1", 1000, 10),),
                "40% of Google Ads visits in the selected dates came from people who were already customers (40 of "
                "100). On brand campaigns it is 40%. PostHog",
                400.0,
            ),
            (
                "under_five_percent",
                (CampaignVisits(campaign="search", visits=1000, customer_visits=40),),
                (),
                None,
                None,
            ),
            (
                "too_few_customer_visits",
                (CampaignVisits(campaign="search", visits=50, customer_visits=20),),
                (),
                None,
                None,
            ),
            (
                "campaign_not_in_the_account",
                (CampaignVisits(campaign="other", visits=100, customer_visits=30),),
                (),
                None,
                None,
            ),
            ("no_goal_counts_as_customer", None, (), None, None),
        ]
    )
    def test_existing_customers_flags_ad_visits_from_customers(
        self,
        _name: str,
        visits: tuple[CampaignVisits, ...] | None,
        terms: tuple[SearchTermStats, ...],
        expected: str | None,
        impact: float | None,
    ) -> None:
        inputs = replace(_inputs((_campaign(),), terms), customer_visits=visits)

        rows = [rec for rec in recommend(inputs) if rec.rule == "existing_customers"]

        assert [(rec.reason.split(" counts someone")[0], rec.impact) for rec in rows] == (
            [(expected, impact)] if expected else []
        )
        for rec in rows:
            validate_identity(rec.identity)


class TestHiddenSearchSpend(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "names_campaigns_by_hidden_spend",
                [("Brand", "SEARCH", 2000, 1500), ("Generic", "SEARCH", 1000, 400), ("Docs", "SEARCH", 1000, 900)],
                "Some spend has no search term in Google Ads, usually because Google hides search terms with few "
                "searches for privacy, so savings from search terms can be higher than shown. "
                "Spend without a search term: Generic $600 (60% of the campaign), Brand $500 (25% of the campaign).",
            ),
            (
                "lists_three_campaigns_at_most",
                [(f"Campaign {i}", "SEARCH", 1000 + i, 0) for i in range(1, 5)],
                "Some spend has no search term in Google Ads, usually because Google hides search terms with few "
                "searches for privacy, so savings from search terms can be higher than shown. "
                "Spend without a search term: Campaign 4 $1,004 (100% of the campaign), "
                "Campaign 3 $1,003 (100% of the campaign), Campaign 2 $1,002 (100% of the campaign) "
                "and 1 more campaign.",
            ),
            ("performance_max_has_no_search_term_cost", [("PMax", "PERFORMANCE_MAX", 1000, 0)], None),
            ("too_small_for_the_account", [("Generic", "SEARCH", 100000, 100000), ("Tiny", "SEARCH", 500, 0)], None),
        ]
    )
    def test_reports_campaigns_with_a_large_hidden_share(
        self, _name: str, rows: list[tuple[str, str, float, float]], expected: str | None
    ) -> None:
        campaigns = [_campaign(id=name, name=name, channel_type=channel, cost=cost) for name, channel, cost, _ in rows]
        term_cost = {name: cost for name, _, _, cost in rows}

        assert hidden_search_spend(campaigns, term_cost, "USD") == expected
