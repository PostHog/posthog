import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any, Optional

from pydantic import BaseModel, ValidationError

from posthog.schema import (
    BaseMathType,
    CachedMarketingAnalyticsRecommendationsQueryResponse,
    CacheMissResponse,
    ConversionGoalFilter1,
    ConversionGoalFilter2,
    ConversionGoalFilter3,
    DateRange,
    GenericCachedQueryResponse,
    IntegrationFilter,
    MarketingAnalyticsBaseColumns,
    MarketingAnalyticsDrillDownLevel,
    MarketingAnalyticsRecommendation,
    MarketingAnalyticsRecommendationsConversionSource,
    MarketingAnalyticsRecommendationsConversionSourceKind,
    MarketingAnalyticsRecommendationsDataGap,
    MarketingAnalyticsRecommendationsDataGapKind,
    MarketingAnalyticsRecommendationsQuery,
    MarketingAnalyticsRecommendationsQueryResponse,
    MarketingAnalyticsRecommendationsSource,
    MarketingAnalyticsRecommendationsSourceType,
    MarketingAnalyticsTableQuery,
    MarketingAnalyticsTargetCpa,
    NativeMarketingSource,
    QueryStatusResponse,
)

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import DatabaseField
from posthog.hogql.database.s3_table import S3Table
from posthog.hogql.parser import parse_select
from posthog.hogql.query import create_default_modifiers_for_team, execute_hogql_query

from posthog.dataclasses import frozen
from posthog.event_usage import AnalyticsProps
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner, ExecutionMode
from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.models import User

from products.marketing_analytics.backend.hogql_queries.access_control import MarketingAnalyticsAccessMixin
from products.marketing_analytics.backend.hogql_queries.brand_suggestions import (
    BrandNameSuggestion,
    SearchTermSpend,
    suggest_brand_names,
)
from products.marketing_analytics.backend.hogql_queries.constants import INTEGRATION_PRIMARY_SOURCE
from products.marketing_analytics.backend.hogql_queries.conversion_goal_conditions import conversion_goal_condition
from products.marketing_analytics.backend.hogql_queries.conversion_goal_processor import goal_sums_a_property
from products.marketing_analytics.backend.hogql_queries.marketing_analytics_base_query_runner import (
    SkippedConversionGoal,
)
from products.marketing_analytics.backend.hogql_queries.marketing_analytics_table_query_runner import (
    MarketingAnalyticsTableQueryRunner,
)
from products.marketing_analytics.backend.hogql_queries.marketing_recommendations import (
    BELOW_AVERAGE,
    CONVERSION_LAG_DAYS,
    DISAPPROVED,
    GOOGLE_ADS_ACCOUNT_LABEL,
    LIMITED_APPROVALS,
    RECOMMENDATION_SOURCE_TYPES,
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
from products.marketing_analytics.backend.hogql_queries.recommendation_settings import (
    DEFAULT_RECOMMENDATION_SETTINGS,
    RecommendationSettings,
    ResolvedTargetCpa,
    conversion_unit,
    resolve_target_cpa,
)
from products.marketing_analytics.backend.hogql_queries.utils import (
    convert_team_conversion_goals_to_objects,
    test_account_conditions,
)
from products.marketing_analytics.backend.recommendation_access import can_resolve
from products.marketing_analytics.backend.recommendation_resolutions import resolutions_by_key
from products.warehouse_sources.backend.facade.api import (
    all_queryable_table_keys,
    list_schemas_for_source,
    list_sources,
)


@frozen
class GoogleAdsSessions:
    total: int
    with_keyword: int


@frozen
class BelowAverageKeywords:
    ctr: tuple[str, ...] = ()
    relevance: tuple[str, ...] = ()


ROW_LIMIT = 50000
# A customer who converted earlier than this is missed, which only undercounts, and the scan stays bounded.
CUSTOMER_LOOKBACK_DAYS = 365
# Steps name a few flagged ads per campaign. The rest only add rows, and some carry no finding worth naming.
FLAGGED_ADS_PER_CAMPAIGN = 20
PLAIN_AD_TEXT_FIELDS = (
    "ad_group_ad_ad_responsive_search_ad_path1",
    "ad_group_ad_ad_responsive_search_ad_path2",
    "ad_group_ad_ad_expanded_text_ad_headline_part1",
    "ad_group_ad_ad_expanded_text_ad_headline_part2",
    "ad_group_ad_ad_expanded_text_ad_headline_part3",
    "ad_group_ad_ad_expanded_text_ad_description",
    "ad_group_ad_ad_expanded_text_ad_description2",
)
DISCLAIMER = (
    "These are suggestions generated by fixed rules applied to your synced Google Ads and Search Console data. "
    "Impact figures are estimates based on past performance, not predictions or guarantees. "
    "You decide what to change, so review each suggestion before editing a campaign."
)
PERFORMANCE_MAX_GAP = (
    "Performance Max search terms are not split by conversion action, so Performance Max campaigns and their search "
    "terms count the primary conversion actions. The account's search term CPA includes them."
)
UNMATCHED_MIN_SHARE = 0.05
POSTHOG_CONVERSIONS_FAILED_GAP = (
    "PostHog conversions could not be counted for this period, so CPAs use the conversions Google Ads reports."
)
NO_CAMPAIGN_ID = "-"
# A target saved for PostHog conversions waits for these instead of reading as saved for other conversions.
TRANSIENT_POSTHOG_GAPS = frozenset(
    {
        MarketingAnalyticsRecommendationsDataGapKind.POSTHOG_CONVERSIONS_NOT_READY,
        MarketingAnalyticsRecommendationsDataGapKind.POSTHOG_CONVERSIONS_FAILED,
    }
)
POSTHOG_CONVERSIONS_NOT_READY_GAP = (
    "PostHog conversions for this period are still being computed, so CPAs count the conversions Google Ads reports. "
    "Check again in a few minutes."
)


@frozen
class TargetCpaAccount:
    customer_id: str
    name: str
    currency: str
    conversion_unit: str
    # The conversions a target saved now would count, as people read them.
    conversion_label: str


@frozen
class PostHogConversions:
    # None when the goals marked for recommendations cannot be counted, so CPAs fall back to Google Ads.
    by_campaign: dict[str, float] | None
    gap: MarketingAnalyticsRecommendationsDataGapKind | None = None
    gap_message: str | None = None
    unmatched_campaigns: tuple[str, ...] = ()
    skipped_goals: tuple[str, ...] = ()
    counted_goals: tuple[str, ...] = ()
    counted_goal_ids: tuple[str, ...] = ()


class _RecommendationGoalsTableQueryRunner(MarketingAnalyticsTableQueryRunner):
    def _get_team_conversion_goals(self) -> list[ConversionGoalFilter1 | ConversionGoalFilter2 | ConversionGoalFilter3]:
        # A CPA divides by conversions, so a goal that sums a value, such as revenue, is counted instead.
        return [
            goal.model_copy(update={"math": BaseMathType.TOTAL, "math_property": None})
            if goal_sums_a_property(goal)
            else goal
            for goal in super()._get_team_conversion_goals()
            if goal.use_in_recommendations
        ]


class MarketingAnalyticsRecommendationsQueryRunner(
    MarketingAnalyticsAccessMixin, AnalyticsQueryRunner[MarketingAnalyticsRecommendationsQueryResponse]
):
    query: MarketingAnalyticsRecommendationsQuery
    response: MarketingAnalyticsRecommendationsQueryResponse
    cached_response: CachedMarketingAnalyticsRecommendationsQueryResponse

    @cached_property
    def query_date_range(self) -> QueryDateRange:
        return QueryDateRange(date_range=self.query.dateRange, team=self.team, interval=None, now=datetime.now())

    @cached_property
    def hogql_database(self) -> Database:
        return Database.create_for(
            team=self.team,
            user=self.user,
            modifiers=create_default_modifiers_for_team(self.team, self.modifiers),
            timings=self.timings,
        )

    @cached_property
    def hogql_context(self) -> HogQLContext:
        return HogQLContext(
            team_id=self.team.pk,
            modifiers=create_default_modifiers_for_team(self.team, self.modifiers),
            database=self.hogql_database,
        )

    def to_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        # The runner never executes this query. Save-time access checks, such as publishing a shared link, compile
        # it as the saving user, so it has to name every warehouse table a run reads.
        sources = self.sources
        if self._recommendation_goals:
            # PostHog conversions map onto the campaigns of every Google Ads source, not only the ones the query names.
            sources = [*sources, *(source for source in self._project_sources() if source.sourceType == "GoogleAds")]
        source_tables = [table for source in sources for field, table in source if field.endswith("Table")]
        goal_tables = [
            goal.get("table_name") for goal in self._recommendation_goals if goal.get("kind") == "DataWarehouseNode"
        ]
        tables = {
            table
            for table in [*source_tables, *goal_tables]
            if isinstance(table, str)
            and (self.hogql_database.has_table(table) or self.hogql_database.is_table_access_denied(table))
        }
        if not tables:
            return ast.SelectQuery(select=[ast.Constant(value=1)])
        return ast.SelectSetQuery.create_from_queries(
            [self._access_probe(table) for table in sorted(tables)], "UNION ALL"
        )

    def _access_probe(self, table: str) -> ast.SelectQuery:
        chain = list[str | int](table.split("."))
        # A saved expression can add a warehouse field that reads another table, and only a selected field gets
        # expanded, so the probe selects every scalar field of a warehouse table: the fields a run reads are among
        # them. Other tables and table-valued fields stay out, because one that fails to compile would skip the check.
        hogql_table = (
            None if self.hogql_database.is_table_access_denied(table) else self.hogql_database.get_table(table)
        )
        fields = (
            [name for name, field in hogql_table.fields.items() if isinstance(field, DatabaseField)]
            if isinstance(hogql_table, S3Table)
            else []
        )
        # Every query in a UNION returns the same columns, so each table's fields go into one array.
        select: ast.Expr = (
            ast.Call(
                name="array",
                args=[ast.Call(name="toString", args=[ast.Field(chain=[*chain, name])]) for name in fields],
            )
            if fields
            else ast.Constant(value=1)
        )
        return ast.SelectQuery(
            select=[select], select_from=ast.JoinExpr(table=ast.Field(chain=chain)), limit=ast.Constant(value=0)
        )

    @cached_property
    def sources(self) -> list[MarketingAnalyticsRecommendationsSource]:
        if self.query.sources is None:
            return self._project_sources()
        return list({source.model_dump_json(): source for source in self.query.sources}.values())

    def get_cache_payload(self) -> dict:
        payload = super().get_cache_payload()
        # Resolutions apply after the cache, so both views of the results share one entry.
        payload["query"].pop("includeResolved", None)
        # These live in the team's config, not in the query, and each one changes the PostHog conversions.
        if self._recommendation_goals:
            config = self.team.marketing_analytics_config
            payload["posthog_conversions"] = {
                "goals": self._recommendation_goals,
                "attribution_mode": config.attribution_mode,
                "attribution_window_days": config.attribution_window_days,
                "campaign_name_mappings": config.campaign_name_mappings,
                "custom_source_mappings": config.custom_source_mappings,
                "campaign_field_preferences": config.campaign_field_preferences,
                "filter_test_accounts": config.filter_test_accounts,
                "test_account_filters": self.team.test_account_filters,
            }
        if self._customer_goals:
            config = self.team.marketing_analytics_config
            payload["customer_goals"] = {
                "goals": self._customer_goals,
                "filter_test_accounts": config.filter_test_accounts,
                "test_account_filters": self.team.test_account_filters,
            }
        payload["settings"] = asdict(self._settings)
        payload["target_cpa_by_account"] = self.team.marketing_analytics_config.target_cpa_by_account
        return payload

    def _is_transient_result(self, cached: GenericCachedQueryResponse) -> bool:
        # Served as fresh, the Google Ads fallback would outlive the precompute it waited for.
        return any(
            gap.kind == MarketingAnalyticsRecommendationsDataGapKind.POSTHOG_CONVERSIONS_NOT_READY
            for gap in getattr(cached, "dataGaps", None) or []
        )

    @cached_property
    def _settings(self) -> RecommendationSettings:
        brand_names = self.team.marketing_analytics_config.brand_names
        return replace(
            DEFAULT_RECOMMENDATION_SETTINGS, brand_names=tuple(brand_names) if brand_names is not None else None
        )

    def _target_cpa(
        self, customer_id: str | None, goal_ids: Sequence[str] | None, actions: list[str] | None, currency: str | None
    ) -> ResolvedTargetCpa:
        saved = (self.team.marketing_analytics_config.target_cpa_by_account or {}).get(customer_id or "")
        unit = conversion_unit(goal_ids, actions)
        target = MarketingAnalyticsTargetCpa.model_validate(saved) if saved else None
        return resolve_target_cpa(target, unit, currency or "")

    @cached_property
    def _customer_goals(self) -> list[dict[str, object]]:
        return [
            goal
            for goal in self.team.marketing_analytics_config.conversion_goals or []
            if goal.get("counts_as_customer")
        ]

    @cached_property
    def _customer_visits(self) -> tuple[CampaignVisits, ...] | None:
        conditions = [
            condition
            for goal in convert_team_conversion_goals_to_objects(self._customer_goals, self.team.pk)
            if (condition := conversion_goal_condition(goal, self.team)) is not None
        ]
        if not conditions:
            return None
        test_accounts = test_account_conditions(self.team, self.team.marketing_analytics_config.filter_test_accounts)
        date_from = self.query_date_range.date_from()
        rows = self._select(
            """
            SELECT visit.campaign, count(), countIf(customer.is_customer = 1 AND customer.since < visit.first_seen)
            FROM (
                SELECT person_id, `$session_id` AS session, min(timestamp) AS first_seen,
                    lower(trim(any(toString(properties.utm_campaign)))) AS campaign
                FROM {table}
                WHERE event = '$pageview' AND timestamp >= {date_from} AND timestamp <= {date_to}
                    AND notEmpty(toString(properties.gclid)) AND notEmpty(`$session_id`) AND {test_accounts}
                GROUP BY person_id, session
            ) AS visit
            LEFT JOIN (
                SELECT person_id, min(timestamp) AS since, 1 AS is_customer
                FROM {table}
                WHERE {customer} AND timestamp >= {lookback} AND timestamp <= {date_to} AND {test_accounts}
                GROUP BY person_id
            ) AS customer ON customer.person_id = visit.person_id
            GROUP BY visit.campaign
            """,
            "events",
            customer=ast.Or(exprs=conditions) if len(conditions) > 1 else conditions[0],
            lookback=ast.Constant(value=date_from - timedelta(days=CUSTOMER_LOOKBACK_DAYS)),
            test_accounts=ast.And(exprs=test_accounts) if test_accounts else ast.Constant(value=True),
        )
        return tuple(
            CampaignVisits(campaign=row[0], visits=int(row[1]), customer_visits=int(row[2])) for row in rows if row[0]
        )

    @cached_property
    def _recommendation_goals(self) -> list[dict[str, object]]:
        return [
            goal
            for goal in self.team.marketing_analytics_config.conversion_goals or []
            if goal.get("use_in_recommendations")
        ]

    @cached_property
    def _goals_runner(self) -> _RecommendationGoalsTableQueryRunner:
        date_range = self.query_date_range
        runner = _RecommendationGoalsTableQueryRunner(
            query=MarketingAnalyticsTableQuery(
                properties=[],
                dateRange=DateRange(
                    date_from=date_range.date_from().isoformat(),
                    date_to=date_range.date_to().isoformat(),
                    explicitDate=True,
                ),
                drillDownLevel=MarketingAnalyticsDrillDownLevel.CAMPAIGN,
                limit=ROW_LIMIT,
                integrationFilter=IntegrationFilter(integrationSourceIds=self._google_ads_source_ids or None),
            ),
            team=self.team,
            user=self.user,
            modifiers=self.modifiers,
            timings=self.timings,
            limit_context=self.limit_context,
        )
        # Share one HogQL database, so the request pays Database.create_for once.
        runner.__dict__["_shared_hogql_database"] = self.hogql_database
        return runner

    @cached_property
    def _countable_goals(
        self,
    ) -> tuple[
        list[ConversionGoalFilter1 | ConversionGoalFilter2 | ConversionGoalFilter3], list[SkippedConversionGoal]
    ]:
        runner = self._goals_runner
        return runner._filter_invalid_conversion_goals(runner._get_team_conversion_goals())

    @cached_property
    def _posthog_conversions(self) -> PostHogConversions | None:
        if not self._recommendation_goals:
            return None
        runner = self._goals_runner
        goals, skipped = self._countable_goals
        if not goals:
            return PostHogConversions(
                by_campaign=None,
                gap=MarketingAnalyticsRecommendationsDataGapKind.POSTHOG_CONVERSION_GOALS_UNUSABLE,
                gap_message="CPAs use the conversions Google Ads reports, because none of the goals marked for "
                "recommendations can be counted: " + " ".join(goal.message for goal in skipped),
            )
        try:
            response = runner.calculate()
        except Exception as error:
            # A broken goal, such as a warehouse goal that lost a column, must not take down every recommendation.
            capture_exception(error)
            return _posthog_conversions_failed()
        if response.hasMore:
            return _posthog_conversions_failed()
        if response.precomputeNotReady:
            return PostHogConversions(
                by_campaign=None,
                gap=MarketingAnalyticsRecommendationsDataGapKind.POSTHOG_CONVERSIONS_NOT_READY,
                gap_message=POSTHOG_CONVERSIONS_NOT_READY_GAP,
            )
        names = [goal.conversion_goal_name for goal in goals]
        google = INTEGRATION_PRIMARY_SOURCE[NativeMarketingSource.GOOGLE_ADS]
        by_campaign: dict[str, float] = defaultdict(float)
        unmatched: dict[str, float] = defaultdict(float)
        for row in response.results:
            cells = {item.key: item.value for item in row}
            conversions = sum(float(cells.get(name) or 0) for name in names)
            campaign_id = cells.get(MarketingAnalyticsBaseColumns.ID)
            if campaign_id and campaign_id != NO_CAMPAIGN_ID:
                by_campaign[str(campaign_id)] += conversions
            # A row without an id holds conversions whose utm_campaign matched no campaign's cost.
            elif conversions and str(cells.get(MarketingAnalyticsBaseColumns.SOURCE) or "").lower() == google:
                unmatched[str(cells.get(MarketingAnalyticsBaseColumns.CAMPAIGN) or "")] += conversions
        return PostHogConversions(
            by_campaign=dict(by_campaign),
            unmatched_campaigns=_unmatched_campaigns(sum(by_campaign.values()), unmatched),
            skipped_goals=tuple(goal.message for goal in skipped),
            counted_goals=tuple(names),
            counted_goal_ids=tuple(str(goal.conversion_goal_id) for goal in goals),
        )

    @cached_property
    def _google_ads_source_ids(self) -> list[str]:
        return [str(source.id) for source in list_sources(self.team.pk) if source.source_type == "GoogleAds"]

    def run(
        self,
        execution_mode: ExecutionMode = ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
        user: Optional[User] = None,
        query_id: Optional[str] = None,
        insight_id: Optional[int] = None,
        dashboard_id: Optional[int] = None,
        cache_age_seconds: Optional[int] = None,
        analytics_props: Optional[AnalyticsProps] = None,
    ) -> CachedMarketingAnalyticsRecommendationsQueryResponse | CacheMissResponse | QueryStatusResponse:
        response = super().run(
            execution_mode=execution_mode,
            user=user,
            query_id=query_id,
            insight_id=insight_id,
            dashboard_id=dashboard_id,
            cache_age_seconds=cache_age_seconds,
            analytics_props=analytics_props,
        )
        if not isinstance(response, CachedMarketingAnalyticsRecommendationsQueryResponse):
            return response
        # The cache holds every candidate without resolutions, so a dismissal or a restore shows on the next
        # read without recomputing the warehouse queries.
        access = self.user_access_control
        # `sources` can name views of the user's own, so without access to every source a user could build a
        # candidate for a guessed term and learn its resolution.
        visible = access is None or can_resolve(self.team.pk, access)
        return response.model_copy(
            update={
                "results": apply_resolutions(
                    response.results,
                    resolutions_by_key(self.team.pk, (rec.identity for rec in response.results)) if visible else {},
                    include_resolved=bool(self.query.includeResolved),
                )
            }
        )

    def _calculate(self) -> MarketingAnalyticsRecommendationsQueryResponse:
        sources = self.sources
        if not sources:
            return MarketingAnalyticsRecommendationsQueryResponse(results=[], disclaimer=DISCLAIMER, dataGaps=[])
        ads = [source for source in sources if source.sourceType == "GoogleAds"]
        organic = [source for source in sources if source.sourceType == "GoogleSearchConsole"]
        date_from, date_to = self.query_date_range.date_from(), self.query_date_range.date_to()
        organic_queries = tuple(query for source in organic for query in self._organic_queries(source))
        site_urls = tuple(url for source in organic for url in self._site_urls(source))
        ranking_pages = tuple(page for source in organic for page in self._ranking_pages(source))
        days = max((date_to - date_from).days + 1, 1)
        results: list[MarketingAnalyticsRecommendation] = []
        data_gaps: list[MarketingAnalyticsRecommendationsDataGap] = []
        # Each ad account has its own campaigns, costs and currency, so rules compare a campaign only with
        # campaigns from the same account. Search Console data is shared because it has no account link.
        posthog = self._posthog_conversions if ads else None
        posthog_by_campaign = posthog.by_campaign if posthog else None
        if posthog:
            data_gaps.extend(_posthog_gaps(posthog))
        for source in ads:
            actions = None if posthog_by_campaign is not None else self._account_conversion_actions(source)
            missing = self._missing_conversion_action_tables(source) if actions else []
            if missing:
                # Campaign and search term CPAs feed each other, so the account falls back as a whole.
                actions = None
            account_assets, campaign_assets = self._linked_assets(source)
            active_keywords, negative_keywords = self._keyword_conflicts(source)
            campaigns = tuple(
                self._campaigns(source, actions, posthog_by_campaign, bool(posthog and posthog.unmatched_campaigns))
            )
            has_performance_max = any(campaign.channel_type == "PERFORMANCE_MAX" for campaign in campaigns)
            data_gaps.extend(self._data_gaps(source, actions, missing, has_performance_max))
            currency = self._currency(source)
            customer_id = self._customer_id(source)
            target = (
                # PostHog conversions are late or failed in this run, and their own gap says why.
                ResolvedTargetCpa(value=None, mismatched=False)
                if posthog is not None and posthog.gap in TRANSIENT_POSTHOG_GAPS
                else self._target_cpa(
                    customer_id,
                    posthog.counted_goal_ids if posthog and posthog_by_campaign is not None else None,
                    actions,
                    currency,
                )
            )
            if target.mismatched:
                data_gaps.append(
                    MarketingAnalyticsRecommendationsDataGap(
                        kind=MarketingAnalyticsRecommendationsDataGapKind.TEAM_TARGET_CPA_MISMATCH,
                        campaignTable=source.campaignTable,
                        message="Your target CPA for this ad account was saved for other conversions or another "
                        "currency, so recommendations do not use it.",
                    )
                )
            term_cost = self._search_term_cost_by_campaign(source)
            if term_cost is not None and (hidden := hidden_search_spend(campaigns, term_cost, currency)):
                data_gaps.append(
                    MarketingAnalyticsRecommendationsDataGap(
                        kind=MarketingAnalyticsRecommendationsDataGapKind.HIDDEN_SEARCH_SPEND,
                        campaignTable=source.campaignTable,
                        message=hidden,
                    )
                )
            results.extend(
                recommend(
                    RecommendationInputs(
                        campaigns=campaigns,
                        search_terms=tuple(self._search_terms(source, actions)),
                        organic_queries=organic_queries,
                        site_urls=site_urls,
                        currency=currency,
                        days=self._days_with_data(source) or days,
                        term_keywords=tuple(self._term_keywords(source)),
                        ranking_pages=ranking_pages,
                        keyword_tracking=self._keyword_tracking(source),
                        ads=tuple(self._ads(source)),
                        keywords=tuple(self._keywords(source, organic_queries)),
                        excluded_searches=self._excluded_searches(source),
                        policy_ads=tuple(self._policy_ads(source)),
                        flagged_ads=tuple(self._flagged_ads(source)),
                        ad_groups=tuple(self._ad_groups(source)),
                        customer_id=customer_id,
                        account_name=self._account_name(source),
                        auto_applied_types=self._auto_applied_types(source),
                        account_assets=account_assets,
                        campaign_assets=campaign_assets,
                        active_keywords=active_keywords,
                        negative_keywords=negative_keywords,
                        customer_visits=self._customer_visits,
                        settings=replace(self._settings, target_cpa=target.value),
                        search_term_conversions=posthog_by_campaign is None,
                        posthog_conversions_unmatched=bool(posthog and posthog.unmatched_campaigns),
                    )
                )
            )
        return MarketingAnalyticsRecommendationsQueryResponse(
            results=dedupe_account_agnostic_rules(results),
            disclaimer=DISCLAIMER,
            dataGaps=data_gaps,
            conversionSource=_conversion_source(posthog) if ads else None,
        )

    def brand_name_suggestions(self) -> list[BrandNameSuggestion]:
        ads = [source for source in self.sources if source.sourceType == "GoogleAds"]
        organic = [source for source in self.sources if source.sourceType == "GoogleSearchConsole"]
        return suggest_brand_names(
            site_urls=[url for source in organic for url in self._site_urls(source)],
            campaign_names={
                campaign_id: name for source in ads for campaign_id, name in self._campaign_names(source).items()
            },
            terms=[
                SearchTermSpend(term=term.term, campaign_id=term.campaign_id, cost=term.cost)
                for source in ads
                for term in self._search_terms(source, None)
            ],
            project_name=self.team.name,
            saved=self.team.marketing_analytics_config.brand_names or [],
        )

    def target_cpa_accounts(self) -> list[TargetCpaAccount]:
        goals = self._countable_goals[0] if self._recommendation_goals else []
        unit = conversion_unit([str(goal.conversion_goal_id) for goal in goals] if goals else None, None)
        label = (
            f"PostHog goals: {', '.join(goal.conversion_goal_name for goal in goals)}"
            if goals
            else "Google Ads primary conversions"
        )
        accounts = []
        for source in self.sources:
            if source.sourceType != "GoogleAds" or not (customer_id := self._customer_id(source)):
                continue
            accounts.append(
                TargetCpaAccount(
                    customer_id=customer_id,
                    name=self._account_name(source),
                    currency=self._currency(source) or "",
                    conversion_unit=unit,
                    conversion_label=label,
                )
            )
        return accounts

    def _campaign_names(self, source: MarketingAnalyticsRecommendationsSource) -> dict[str, str]:
        if not self._readable(source.campaignTable):
            return {}
        assert source.campaignTable
        return {
            row[0]: row[1]
            for row in self._select(
                "SELECT toString(campaign_id), any(campaign_name) FROM {table} GROUP BY campaign_id",
                source.campaignTable,
            )
            if row[1]
        }

    def _project_sources(self) -> list[MarketingAnalyticsRecommendationsSource]:
        table_keys = all_queryable_table_keys(self.team.pk)
        sources = []
        for source in list_sources(self.team.pk):
            if source.source_type not in RECOMMENDATION_SOURCE_TYPES:
                continue
            tables = {
                schema.name: table_keys[schema.table_id].queryable_key
                for schema in list_schemas_for_source(source.id, self.team.pk)
                if schema.should_sync
                and schema.last_synced_at is not None
                and schema.table_id is not None
                and schema.table_id in table_keys
            }
            recommendation_source = _recommendation_source(source.source_type, tables)
            if recommendation_source is not None:
                sources.append(recommendation_source)
        return sources

    def _readable(self, table: str | None) -> bool:
        if not table:
            return False
        return self.hogql_database.has_table(table) and not self.hogql_database.is_table_access_denied(table)

    def _has_field(self, table: str, field: str) -> bool:
        return self.hogql_database.get_table(table.split(".")).has_field(field)

    def _field(self, table: str, field: str) -> ast.Expr:
        if self._has_field(table, field):
            return ast.Field(chain=[field])
        return ast.Constant(value=None)

    def _select(self, sql: str, table: str, **placeholders: ast.Expr) -> list[list[Any]]:
        date_range = self.query_date_range
        result = execute_hogql_query(
            query_type="marketing_analytics_recommendations_query",
            query=parse_select(
                # HogQL caps a query without a LIMIT at 100 rows, and accounts often have more campaigns.
                sql if "LIMIT" in sql else f"{sql}\nLIMIT {ROW_LIMIT}",
                placeholders={
                    "table": ast.Field(chain=list[str | int](table.split("."))),
                    "date_from": ast.Constant(value=date_range.date_from()),
                    "date_to": ast.Constant(value=date_range.date_to()),
                    **placeholders,
                },
            ),
            context=self.hogql_context,
            team=self.team,
            user=self.user,
            timings=self.timings,
            modifiers=self.modifiers,
            limit_context=self.limit_context,
        )
        return result.results or []

    def _campaigns(
        self,
        source: MarketingAnalyticsRecommendationsSource,
        actions: list[str] | None,
        posthog_by_campaign: dict[str, float] | None,
        has_unmatched_conversions: bool,
    ) -> list[CampaignStats]:
        if not self._readable(source.campaignTable) or not self._readable(source.campaignStatsTable):
            return []
        assert source.campaignTable and source.campaignStatsTable
        definitions = {
            row[0]: row
            for row in self._select(
                """
                SELECT toString(campaign_id), any(campaign_name), any(campaign_advertising_channel_type),
                    any({primary_status}), any(toString({status_reasons})),
                    any(campaign_budget_amount_micros) / 1000000, any({recommended_budget}) / 1000000,
                    any(toString({budget_id})), any(toString({serving_status})), any({target_cpa}) / 1000000,
                    any(toString({tracking_url_template})), any(toString({search_partners})),
                    any(toString({display})), any(toString({geo_target_type}))
                FROM {table} GROUP BY campaign_id
                """,
                source.campaignTable,
                primary_status=self._field(source.campaignTable, "campaign_primary_status"),
                status_reasons=self._field(source.campaignTable, "campaign_primary_status_reasons"),
                recommended_budget=self._field(
                    source.campaignTable, "campaign_budget_recommended_budget_amount_micros"
                ),
                budget_id=self._field(source.campaignTable, "campaign_campaign_budget"),
                serving_status=self._field(source.campaignTable, "campaign_status"),
                target_cpa=self._field(source.campaignTable, "campaign_target_cpa_target_cpa_micros"),
                tracking_url_template=self._field(source.campaignTable, "campaign_tracking_url_template"),
                search_partners=self._field(source.campaignTable, "campaign_network_settings_target_search_network"),
                display=self._field(source.campaignTable, "campaign_network_settings_target_content_network"),
                geo_target_type=self._field(
                    source.campaignTable, "campaign_geo_target_type_setting_positive_geo_target_type"
                ),
            )
        }
        spend = {
            row[0]: row
            for row in self._select(
                """
                SELECT toString(campaign_id), sum(toFloat(metrics_cost_micros)) / 1000000, sum(toFloat(metrics_conversions))
                FROM {table}
                WHERE toDate(segments_date) >= toDate({date_from}) AND toDate(segments_date) <= toDate({date_to})
                GROUP BY campaign_id
                """,
                source.campaignStatsTable,
            )
        }
        spend_changes = self._spend_changes(source.campaignStatsTable)
        networks = self._network_spend(source.campaignStatsTable)
        shares = self._impression_shares(source.campaignImpressionShareTable)
        selected = self._selected_campaign_conversions(source.campaignConversionActionTable, actions)
        performance_max_terms = self._readable(source.performanceMaxSearchTermTable)
        campaigns = []
        for campaign_id, (_, cost, google_conversions) in spend.items():
            definition = definitions.get(campaign_id)
            if not definition or not cost:
                continue
            conversions = google_conversions
            if posthog_by_campaign is not None:
                conversions = posthog_by_campaign.get(campaign_id, 0.0)
            # Performance Max search terms count primary actions, and its brand leak subtracts them from the campaign.
            elif selected is not None and not (definition[2] == "PERFORMANCE_MAX" and performance_max_terms):
                conversions = selected.get(campaign_id, 0.0)
            share = shares.get(campaign_id, (None, None, None))
            campaign_networks = networks.get(campaign_id, {})
            campaigns.append(
                CampaignStats(
                    id=campaign_id,
                    name=definition[1] or campaign_id,
                    channel_type=definition[2],
                    # Older syncs lack primary_status, and campaign_status still tells paused and removed apart.
                    primary_status=definition[3] or definition[8] or None,
                    status_reasons=_parse_reasons(definition[4]),
                    daily_budget=definition[5],
                    recommended_daily_budget=definition[6] or None,
                    cost=float(cost),
                    conversions=float(conversions or 0),
                    impression_share=share[0],
                    lost_to_budget=share[1],
                    lost_to_rank=share[2],
                    budget_id=definition[7] or None,
                    # Google Ads bids to the target with primary actions, so it is no benchmark for other conversions.
                    target_cpa=(definition[9] or None) if selected is None and posthog_by_campaign is None else None,
                    tracking_url_template=definition[10] or None,
                    # With conversions that match no campaign, a campaign without any may own some of them.
                    conversions_measured=not (has_unmatched_conversions and not conversions),
                    google_conversions=float(google_conversions or 0) if posthog_by_campaign is not None else None,
                    spend_change=spend_changes.get(campaign_id),
                    targets_search_partners=_setting(definition[11]),
                    targets_display=_setting(definition[12]),
                    positive_geo_target_type=definition[13] or None,
                    google_search_spend=campaign_networks.get("SEARCH"),
                    search_partners_spend=campaign_networks.get("SEARCH_PARTNERS"),
                    display_spend=campaign_networks.get("CONTENT"),
                )
            )
        return campaigns

    def _spend_changes(self, table: str) -> dict[str, SpendChange]:
        date_from, date_to = self.query_date_range.date_from(), self.query_date_range.date_to()
        days = max((date_to - date_from).days + 1, 1)
        current_to = date_to - timedelta(days=CONVERSION_LAG_DAYS)
        current_from = current_to - timedelta(days=days - 1)
        previous_from = current_from - timedelta(days=days)
        placeholders = {
            "previous_from": ast.Constant(value=previous_from),
            "current_from": ast.Constant(value=current_from),
            "current_to": ast.Constant(value=current_to),
        }
        synced_days = self._select(
            """
            SELECT count(DISTINCT toDate(segments_date)) FROM {table}
            WHERE toDate(segments_date) >= toDate({previous_from}) AND toDate(segments_date) < toDate({current_from})
            """,
            table,
            **placeholders,
        )
        # A source that started syncing during the previous period would read as a rise in spend.
        if not synced_days or synced_days[0][0] < days:
            return {}
        return {
            row[0]: SpendChange(
                days=days,
                previous_cost=float(row[1] or 0),
                previous_conversions=float(row[2] or 0),
                current_cost=float(row[3] or 0),
                current_conversions=float(row[4] or 0),
            )
            for row in self._select(
                """
                SELECT toString(campaign_id),
                    sumIf(toFloat(metrics_cost_micros), toDate(segments_date) < toDate({current_from})) / 1000000,
                    sumIf(toFloat(metrics_conversions), toDate(segments_date) < toDate({current_from})),
                    sumIf(toFloat(metrics_cost_micros), toDate(segments_date) >= toDate({current_from})) / 1000000,
                    sumIf(toFloat(metrics_conversions), toDate(segments_date) >= toDate({current_from}))
                FROM {table}
                WHERE toDate(segments_date) >= toDate({previous_from}) AND toDate(segments_date) <= toDate({current_to})
                GROUP BY campaign_id
                """,
                table,
                **placeholders,
            )
        }

    def _network_spend(self, table: str) -> dict[str, dict[str, NetworkSpend]]:
        by_campaign: dict[str, dict[str, NetworkSpend]] = defaultdict(dict)
        if not self._has_field(table, "segments_ad_network_type"):
            return by_campaign
        for row in self._select(
            """
                SELECT toString(campaign_id), toString(segments_ad_network_type),
                    sum(toFloat(metrics_cost_micros)) / 1000000, sum(toFloat(metrics_conversions))
                FROM {table}
                WHERE toDate(segments_date) >= toDate({date_from}) AND toDate(segments_date) <= toDate({date_to})
                GROUP BY campaign_id, segments_ad_network_type
                """,
            table,
        ):
            by_campaign[row[0]][row[1]] = NetworkSpend(cost=float(row[2] or 0), conversions=float(row[3] or 0))
        return by_campaign

    @cached_property
    def _google_ads_sessions(self) -> GoogleAdsSessions:
        # gclid is the one parameter every auto-tagged Google Ads click carries, so it finds paid sessions without
        # relying on the UTMs this rule checks. It cannot tell ad accounts apart, so every account shares the count.
        #
        # Counted from events because the sessions table aggregates every session in the range before it can
        # filter on gclid, so its memory grows with all traffic instead of with paid traffic. Every event type
        # counts: a session often carries its gclid on events other than the pageview.
        rows = self._select(
            """
            SELECT
                uniqExact($session_id),
                uniqExactIf($session_id, notEmpty(coalesce(toString(properties.utm_term), '')))
            FROM {table}
            WHERE timestamp >= {date_from} AND timestamp <= {date_to}
                AND notEmpty(coalesce(toString(properties.gclid), ''))
                AND notEmpty($session_id)
            """,
            "events",
        )
        if not rows:
            return GoogleAdsSessions(total=0, with_keyword=0)
        return GoogleAdsSessions(total=int(rows[0][0] or 0), with_keyword=int(rows[0][1] or 0))

    def _keyword_tracking(self, source: MarketingAnalyticsRecommendationsSource) -> KeywordTracking | None:
        sessions = self._google_ads_sessions
        if not sessions.total:
            return None
        template, suffix = None, None
        table = source.customerTable
        if self._readable(table):
            assert table
            rows = self._select(
                "SELECT any(toString({template})), any(toString({suffix})) FROM {table}",
                table,
                template=self._field(table, "customer_tracking_url_template"),
                suffix=self._field(table, "customer_final_url_suffix"),
            )
            if rows:
                template, suffix = rows[0]
        return KeywordTracking(
            sessions=sessions.total,
            sessions_with_keyword=sessions.with_keyword,
            account_tracking_url_template=template or None,
            account_final_url_suffix=suffix or None,
        )

    def _account_name(self, source: MarketingAnalyticsRecommendationsSource) -> str:
        table = source.customerTable
        if self._readable(table):
            assert table
            rows = self._select(
                "SELECT any(toString({name})) FROM {table}", table, name=self._field(table, "customer_descriptive_name")
            )
            if rows and rows[0][0]:
                return rows[0][0]
        customer_id = self._customer_id(source)
        if customer_id and len(customer_id) == 10:
            customer_id = f"{customer_id[:3]}-{customer_id[3:6]}-{customer_id[6:]}"
        return f"{GOOGLE_ADS_ACCOUNT_LABEL} {customer_id}" if customer_id else GOOGLE_ADS_ACCOUNT_LABEL

    def _impression_shares(self, table: str | None) -> dict[str, tuple[float | None, ...]]:
        if not table or not self._readable(table):
            return {}
        fields = {
            name: self._field(table, f"metrics_search_{name}")
            for name in (
                "impression_share",
                "budget_lost_impression_share",
                "rank_lost_impression_share",
            )
        }
        rows = self._select(
            """
            SELECT toString(campaign_id),
                sumIf(toFloat({impression_share}) * metrics_impressions, {impression_share} IS NOT NULL)
                    / nullIf(sumIf(metrics_impressions, {impression_share} IS NOT NULL), 0),
                sumIf(toFloat({budget_lost_impression_share}) * metrics_impressions, {budget_lost_impression_share} IS NOT NULL)
                    / nullIf(sumIf(metrics_impressions, {budget_lost_impression_share} IS NOT NULL), 0),
                sumIf(toFloat({rank_lost_impression_share}) * metrics_impressions, {rank_lost_impression_share} IS NOT NULL)
                    / nullIf(sumIf(metrics_impressions, {rank_lost_impression_share} IS NOT NULL), 0)
            FROM {table}
            WHERE toDate(segments_date) >= toDate({date_from}) AND toDate(segments_date) <= toDate({date_to})
            GROUP BY campaign_id
            """,
            table,
            **fields,
        )
        return {row[0]: tuple(row[1:]) for row in rows}

    def _account_conversion_actions(self, source: MarketingAnalyticsRecommendationsSource) -> list[str] | None:
        actions = self.query.conversionActions
        if not actions:
            return None
        customer_id = self._customer_id(source)
        if customer_id is None:
            return list(actions)
        # Resource names carry the customer ID, so another account's actions would zero this account's conversions.
        # Actions shared from a manager account carry the manager's ID, so the account's own split rows count too.
        reported = self._reported_conversion_actions(source.campaignConversionActionTable, actions)
        own = [action for action in actions if action.startswith(f"customers/{customer_id}/") or action in reported]
        return own or None

    def _reported_conversion_actions(self, table: str | None, actions: list[str]) -> set[str]:
        if not self._readable(table):
            return set()
        assert table
        rows = self._select(
            "SELECT DISTINCT segments_conversion_action FROM {table} WHERE has({actions}, segments_conversion_action)",
            table,
            actions=ast.Constant(value=actions),
        )
        return {row[0] for row in rows}

    def _customer_id(self, source: MarketingAnalyticsRecommendationsSource) -> str | None:
        table = source.campaignTable
        if not self._readable(table):
            return None
        assert table
        if not self._has_field(table, "customer_id"):
            return None
        rows = self._select("SELECT any(toString(customer_id)) FROM {table}", table)
        return rows[0][0] if rows and rows[0][0] else None

    def _missing_conversion_action_tables(self, source: MarketingAnalyticsRecommendationsSource) -> list[str]:
        missing = []
        if not self._readable(source.campaignConversionActionTable):
            missing.append("campaign_conversion_action_stats")
        if self._readable(source.searchTermTable) and not self._readable(source.searchTermConversionActionTable):
            missing.append("search_term_conversion_action_stats")
        return missing

    def _data_gaps(
        self,
        source: MarketingAnalyticsRecommendationsSource,
        actions: list[str] | None,
        missing: list[str],
        has_performance_max: bool,
    ) -> list[MarketingAnalyticsRecommendationsDataGap]:
        if missing:
            tables = " and ".join(missing)
            verb, pronoun = ("is", "it") if len(missing) == 1 else ("are", "them")
            message = (
                f"CPAs count the primary conversion actions, because {tables} {verb} not synced. "
                f"Sync {pronoun} to count only the selected conversion actions."
            )
            kind = MarketingAnalyticsRecommendationsDataGapKind.CONVERSION_ACTION_TABLES_NOT_SYNCED
        elif actions and has_performance_max and self._readable(source.performanceMaxSearchTermTable):
            message = PERFORMANCE_MAX_GAP
            kind = MarketingAnalyticsRecommendationsDataGapKind.PERFORMANCE_MAX_SEARCH_TERMS_COUNT_PRIMARY_CONVERSIONS
        else:
            return []
        return [
            MarketingAnalyticsRecommendationsDataGap(kind=kind, campaignTable=source.campaignTable, message=message)
        ]

    def _selected_campaign_conversions(self, table: str | None, actions: list[str] | None) -> dict[str, float] | None:
        if not actions or not table:
            return None
        # metrics_conversions counts primary actions only, so a selected secondary action is read from all_conversions.
        rows = self._select(
            """
            SELECT toString(campaign_id), sum(toFloat(metrics_all_conversions))
            FROM {table}
            WHERE toDate(segments_date) >= toDate({date_from}) AND toDate(segments_date) <= toDate({date_to})
                AND has({actions}, segments_conversion_action)
            GROUP BY campaign_id
            """,
            table,
            actions=ast.Constant(value=actions),
        )
        return {row[0]: float(row[1] or 0) for row in rows}

    def _search_term_cost_by_campaign(self, source: MarketingAnalyticsRecommendationsSource) -> dict[str, float] | None:
        # Summed apart from the search term rows, which stop at the row limit and would make the rest look hidden.
        if not self._readable(source.searchTermTable) or not self._readable(source.campaignStatsTable):
            return None
        assert source.searchTermTable and source.campaignStatsTable
        rows = self._select(
            """
            SELECT toString(campaign_id), sum(toFloat(metrics_cost_micros)) / 1000000, max(toDate(segments_date))
            FROM {table}
            WHERE toDate(segments_date) >= toDate({date_from}) AND toDate(segments_date) <= toDate({date_to})
            GROUP BY campaign_id
            """,
            source.searchTermTable,
        )
        if not rows:
            return None
        # Other channels keep serving after Search stops, so only campaigns with search terms date the sync.
        last_campaign_day = self._select(
            """
            SELECT max(toDate(segments_date)) FROM {table}
            WHERE toDate(segments_date) >= toDate({date_from}) AND toDate(segments_date) <= toDate({date_to})
                AND has({campaign_ids}, toString(campaign_id))
            """,
            source.campaignStatsTable,
            campaign_ids=ast.Constant(value=[row[0] for row in rows]),
        )
        # The two tables sync apart, so days the search terms have not synced yet would look hidden.
        if (
            not last_campaign_day
            or not last_campaign_day[0][0]
            or max(row[2] for row in rows) < last_campaign_day[0][0]
        ):
            return None
        return {row[0]: float(row[1] or 0) for row in rows}

    def _search_terms(
        self, source: MarketingAnalyticsRecommendationsSource, actions: list[str] | None
    ) -> list[SearchTermStats]:
        terms: list[SearchTermStats] = []
        for table, term_field, status_field, split_table in (
            (
                source.searchTermTable,
                "search_term_view_search_term",
                "search_term_view_status",
                source.searchTermConversionActionTable,
            ),
            (source.performanceMaxSearchTermTable, "campaign_search_term_view_search_term", None, None),
        ):
            if not table or not self._readable(table):
                continue
            # Joined in the same query, so the row limit keeps each term's selected conversions with its cost.
            selected_join = (
                """
                LEFT JOIN (
                    SELECT lower(trim(search_term_view_search_term)) AS split_term, toString(campaign_id) AS split_campaign,
                        sum(toFloat(metrics_all_conversions)) AS split_conversions
                    FROM {split_table}
                    WHERE toDate(segments_date) >= toDate({date_from}) AND toDate(segments_date) <= toDate({date_to})
                        AND has({actions}, segments_conversion_action)
                    GROUP BY split_term, split_campaign
                ) AS selected
                ON selected.split_term = lower(trim({term})) AND selected.split_campaign = toString(campaign_id)
                """
                if actions and split_table
                else ""
            )
            conversions = (
                "coalesce(any(selected.split_conversions), 0)" if selected_join else "sum(toFloat(metrics_conversions))"
            )
            # Performance Max search terms have no ad groups.
            ad_groups = "groupUniqArray(toString(ad_group_id))" if self._has_field(table, "ad_group_id") else "NULL"
            # Days synced before a search became a negative or a keyword keep their old status, so the latest day decides.
            # On that day an ad group that still serves the search outranks one that excludes it.
            rows = self._select(
                f"""
                SELECT lower(trim({{term}})) AS term, toString(campaign_id), sum(metrics_clicks), sum(metrics_impressions),
                    sum(toFloat(metrics_cost_micros)) / 1000000, {conversions}, argMax(toString({{status}}), tuple(segments_date, toString({{status}}) NOT LIKE '%EXCLUDED%')),
                    sumIf(toFloat({{absolute_top}}) * metrics_impressions, {{absolute_top}} IS NOT NULL)
                        / nullIf(sumIf(metrics_impressions, {{absolute_top}} IS NOT NULL), 0),
                    {ad_groups}
                FROM {{table}}
                {selected_join}
                WHERE toDate(segments_date) >= toDate({{date_from}}) AND toDate(segments_date) <= toDate({{date_to}})
                    AND notEmpty(term)
                GROUP BY term, campaign_id
                ORDER BY sum(metrics_cost_micros) DESC
                LIMIT {ROW_LIMIT}
                """,
                table,
                term=ast.Field(chain=[term_field]),
                status=ast.Field(chain=[status_field]) if status_field else ast.Constant(value="NONE"),
                absolute_top=self._field(table, "metrics_absolute_top_impression_percentage"),
                **(
                    {
                        "split_table": ast.Field(chain=list[str | int](split_table.split("."))),
                        "actions": ast.Constant(value=actions),
                    }
                    if actions and split_table
                    else {}
                ),
            )
            terms.extend(
                SearchTermStats(
                    term=row[0],
                    campaign_id=row[1],
                    clicks=float(row[2] or 0),
                    impressions=float(row[3] or 0),
                    cost=float(row[4] or 0),
                    conversions=float(row[5] or 0),
                    status=row[6] or "NONE",
                    absolute_top_percentage=row[7],
                    ad_group_ids=tuple(row[8] or ()),
                )
                for row in rows
            )
        return terms

    def _term_keywords(self, source: MarketingAnalyticsRecommendationsSource) -> list[TermKeywordStats]:
        if not source.searchTermKeywordTable or not self._readable(source.searchTermKeywordTable):
            return []
        rows = self._select(
            f"""
            SELECT lower(trim(search_term_view_search_term)) AS term, toString(campaign_id), segments_keyword_info_text,
                toString(segments_keyword_info_match_type), sum(toFloat(metrics_cost_micros)) / 1000000 AS cost
            FROM {{table}}
            WHERE toDate(segments_date) >= toDate({{date_from}}) AND toDate(segments_date) <= toDate({{date_to}})
                AND notEmpty(term)
            GROUP BY term, campaign_id, segments_keyword_info_text, segments_keyword_info_match_type
            ORDER BY cost DESC
            LIMIT {ROW_LIMIT}
            """,
            source.searchTermKeywordTable,
        )
        return [
            TermKeywordStats(
                term=row[0], campaign_id=row[1], keyword=row[2] or "", match_type=row[3] or "", cost=float(row[4] or 0)
            )
            for row in rows
            if row[2]
        ]

    def _keywords(
        self, source: MarketingAnalyticsRecommendationsSource, organic_queries: tuple[OrganicQueryStats, ...]
    ) -> list[Keyword]:
        # Only organic queries can become a keyword gap, so the account's other keywords are not read.
        if (
            not organic_queries
            or not source.keywordTable
            or not self._readable(source.keywordTable)
            or not source.campaignTable
            or not self._readable(source.campaignTable)
        ):
            return []
        rows = self._select(
            """
            SELECT DISTINCT lower(trim(keyword.ad_group_criterion_keyword_text)) AS text, toString(keyword.campaign_id),
                campaign.channel_type, campaign.status
            FROM {table} AS keyword
            INNER JOIN (
                SELECT toString(campaign_id) AS id, any(campaign_advertising_channel_type) AS channel_type,
                    any(coalesce(nullIf(toString({primary_status}), ''), toString({serving_status}))) AS status
                FROM {campaigns}
                GROUP BY campaign_id
            ) AS campaign ON campaign.id = toString(keyword.campaign_id)
            WHERE toString(keyword.ad_group_criterion_status) = 'ENABLED' AND text IN {queries}
            """,
            source.keywordTable,
            campaigns=ast.Field(chain=list[str | int](source.campaignTable.split("."))),
            primary_status=self._field(source.campaignTable, "campaign_primary_status"),
            serving_status=self._field(source.campaignTable, "campaign_status"),
            queries=ast.Tuple(
                exprs=[ast.Constant(value=query) for query in sorted({q.query for q in organic_queries})]
            ),
        )
        return [
            Keyword(text=row[0], campaign_id=row[1], channel_type=row[2] or None, campaign_status=row[3] or None)
            for row in rows
        ]

    def _excluded_searches(self, source: MarketingAnalyticsRecommendationsSource) -> frozenset[ExcludedSearch]:
        table = source.searchTermTable
        if not table or not self._readable(table) or not self._has_field(table, "search_term_view_status"):
            return frozenset()
        # Read up to today, so a negative added after the selected dates still counts. An excluded search stops getting
        # rows, so the latest day decides, and on that day an ad group that still serves the search outranks one that
        # excludes it.
        rows = self._select(
            f"""
            SELECT lower(trim(search_term_view_search_term)) AS term, toString(campaign_id) AS campaign
            FROM {{table}}
            WHERE toDate(segments_date) >= toDate({{date_from}}) AND notEmpty(term)
            GROUP BY term, campaign
            HAVING argMax(
                toString(search_term_view_status),
                tuple(segments_date, toString(search_term_view_status) NOT LIKE '%EXCLUDED%')
            ) LIKE '%EXCLUDED%'
            LIMIT {ROW_LIMIT}
            """,
            table,
        )
        return frozenset(ExcludedSearch(term=row[0], campaign_id=row[1]) for row in rows)

    def _ads(self, source: MarketingAnalyticsRecommendationsSource) -> list[Ad]:
        if not source.adTable or not self._readable(source.adTable):
            return []
        rows = self._select(
            """
            SELECT toString(ad_group_id), {headlines}, {descriptions}, toString(campaign_id), {final_urls}, {plain}
            FROM {table}
            WHERE ad_group_ad_status = 'ENABLED'
            """,
            source.adTable,
            headlines=self._field(source.adTable, "ad_group_ad_ad_responsive_search_ad_headlines"),
            descriptions=self._field(source.adTable, "ad_group_ad_ad_responsive_search_ad_descriptions"),
            final_urls=self._field(source.adTable, "ad_group_ad_ad_final_urls"),
            # Expanded text ads still serve next to responsive ones, so their text is part of the ad group's copy too.
            plain=ast.Array(exprs=[self._field(source.adTable, field) for field in PLAIN_AD_TEXT_FIELDS]),
        )
        return [
            Ad(
                ad_group_id=row[0],
                texts=(*_asset_texts(row[1]), *_asset_texts(row[2]), *(text for text in row[5] if text)),
                campaign_id=row[3],
                final_urls=_json_strings(row[4]),
            )
            for row in rows
            if row[0]
        ]

    def _ad_groups(self, source: MarketingAnalyticsRecommendationsSource) -> list[AdGroupAds]:
        ad_table, ad_group_table, stats_table = source.adTable, source.adGroupTable, source.adGroupStatsTable
        if not (
            ad_table
            and ad_group_table
            and stats_table
            and all(self._readable(table) for table in (ad_table, ad_group_table, stats_table))
            # Without them every ad group would look like it has no responsive search ad.
            and self._has_field(ad_table, "ad_group_ad_ad_type")
            and self._has_field(ad_table, "ad_group_ad_ad_strength")
            and self._has_field(ad_group_table, "ad_group_type")
        ):
            return []
        strengths = {
            row[0]: tuple(row[1])
            for row in self._select(
                """
                SELECT toString(ad_group_id), groupArray(toString(ad_group_ad_ad_strength))
                FROM {table}
                WHERE ad_group_ad_status = 'ENABLED' AND toString(ad_group_ad_ad_type) = 'RESPONSIVE_SEARCH_AD'
                GROUP BY ad_group_id
                """,
                ad_table,
            )
        }
        spend = {
            row[0]: (float(row[1] or 0), float(row[2] or 0), float(row[3] or 0))
            for row in self._select(
                """
                SELECT toString(ad_group_id), sum(toFloat(metrics_cost_micros)) / 1000000,
                    sum(toFloat(metrics_impressions)), sum(toFloat(metrics_conversions))
                FROM {table}
                WHERE toDate(segments_date) >= toDate({date_from}) AND toDate(segments_date) <= toDate({date_to})
                GROUP BY ad_group_id
                """,
                stats_table,
            )
        }
        ratings = self._below_average_keywords(source)
        return [
            AdGroupAds(
                campaign_id=row[0],
                ad_group_id=row[1],
                name=row[2] or row[1],
                cost=spend[row[1]][0],
                impressions=spend[row[1]][1],
                google_conversions=spend[row[1]][2],
                target_cpa=float(row[3]) / 1000000 if row[3] else None,
                ad_strengths=strengths.get(row[1], ()),
                below_average_ctr_keywords=ratings.get(row[1], BelowAverageKeywords()).ctr,
                below_average_relevance_keywords=ratings.get(row[1], BelowAverageKeywords()).relevance,
            )
            for row in self._select(
                """
                SELECT toString(campaign_id), toString(ad_group_id), any(ad_group_name), any(toFloat({target_cpa}))
                FROM {table}
                WHERE ad_group_status = 'ENABLED' AND toString(ad_group_type) = 'SEARCH_STANDARD'
                GROUP BY campaign_id, ad_group_id
                """,
                ad_group_table,
                target_cpa=self._field(ad_group_table, "ad_group_effective_target_cpa_micros"),
            )
            if row[1] in spend and spend[row[1]][0]
        ]

    def _keyword_conflicts(
        self, source: MarketingAnalyticsRecommendationsSource
    ) -> tuple[tuple[ActiveKeyword, ...], tuple[NegativeKeyword, ...]]:
        negatives: list[NegativeKeyword] = []
        for table, level in ((source.campaignCriterionTable, "campaign"), (source.adGroupCriterionTable, "ad_group")):
            if not table or not self._readable(table):
                continue
            prefix = f"{level}_criterion"
            ad_group = "toString(ad_group_id)" if level == "ad_group" else "''"
            negatives.extend(
                NegativeKeyword(campaign_id=row[0], ad_group_id=row[1] or None, text=row[2], match_type=row[3])
                for row in self._select(
                    f"""
                    SELECT toString(campaign_id), {ad_group}, lower(trim({prefix}_keyword_text)),
                        toString({prefix}_keyword_match_type)
                    FROM {{table}}
                    WHERE lower(toString({prefix}_negative)) IN ('true', '1')
                        AND toString({prefix}_status) = 'ENABLED' AND trim({prefix}_keyword_text) != ''
                    """,
                    table,
                )
            )
        keyword_table = source.keywordTable
        if not negatives or not keyword_table or not self._readable(keyword_table):
            return (), ()
        rows = self._select(
            """
            SELECT DISTINCT toString(campaign_id), toString(ad_group_id), lower(trim(ad_group_criterion_keyword_text))
            FROM {table}
            WHERE toString(ad_group_criterion_status) = 'ENABLED' AND trim(ad_group_criterion_keyword_text) != ''
            """,
            keyword_table,
        )
        # A keyword in a paused ad group shows no ads anyway, so a negative there blocks nothing that runs.
        if source.adGroupTable and self._readable(source.adGroupTable):
            enabled = {
                row[0]
                for row in self._select(
                    "SELECT DISTINCT toString(ad_group_id) FROM {table} WHERE toString(ad_group_status) = 'ENABLED'",
                    source.adGroupTable,
                )
            }
            rows = [row for row in rows if row[1] in enabled]
        active = tuple(ActiveKeyword(campaign_id=row[0], ad_group_id=row[1], text=row[2]) for row in rows)
        return active, tuple(negatives)

    def _linked_assets(
        self, source: MarketingAnalyticsRecommendationsSource
    ) -> tuple[LinkedAssets | None, tuple[CampaignAssets, ...]]:
        customer, campaign = source.customerAssetTable, source.campaignAssetTable
        if not customer or not campaign or not self._readable(customer) or not self._readable(campaign):
            return None, ()
        # Links that Google will not serve, such as disapproved assets, do not count toward the recommended number.
        serving = (
            "toString({status}) = 'ENABLED' AND toString({primary_status}) NOT IN ('NOT_ELIGIBLE', 'REMOVED', 'PAUSED')"
        )
        counts = f"""
            countIf(toString({{field_type}}) = 'SITELINK' AND {serving}),
            countIf(toString({{field_type}}) = 'CALLOUT' AND {serving})
        """
        account = self._select(
            f"SELECT {counts} FROM {{table}}",
            customer,
            field_type=ast.Field(chain=["customer_asset_field_type"]),
            status=ast.Field(chain=["customer_asset_status"]),
            primary_status=ast.Field(chain=["customer_asset_primary_status"]),
        )
        rows = self._select(
            f"SELECT toString(campaign_id), {counts} FROM {{table}} GROUP BY campaign_id",
            campaign,
            field_type=ast.Field(chain=["campaign_asset_field_type"]),
            status=ast.Field(chain=["campaign_asset_status"]),
            primary_status=ast.Field(chain=["campaign_asset_primary_status"]),
        )
        return (
            LinkedAssets(sitelinks=int(account[0][0] or 0), callouts=int(account[0][1] or 0)),
            tuple(
                CampaignAssets(campaign_id=row[0], assets=LinkedAssets(sitelinks=int(row[1]), callouts=int(row[2])))
                for row in rows
            ),
        )

    def _auto_applied_types(self, source: MarketingAnalyticsRecommendationsSource) -> tuple[str, ...]:
        table = source.recommendationSubscriptionTable
        if not table or not self._readable(table):
            return ()
        rows = self._select(
            """
            SELECT DISTINCT toString(recommendation_subscription_type)
            FROM {table}
            WHERE toString(recommendation_subscription_status) = 'ACTIVE'
            ORDER BY 1
            """,
            table,
        )
        return tuple(row[0] for row in rows if row[0])

    def _below_average_keywords(
        self, source: MarketingAnalyticsRecommendationsSource
    ) -> dict[str, BelowAverageKeywords]:
        table = source.keywordTable
        if not table or not self._readable(table):
            return {}
        rows = self._select(
            """
            SELECT toString(ad_group_id),
                arraySort(groupUniqArrayIf(lower(trim(ad_group_criterion_keyword_text)), toString({ctr}) = {below_average})),
                arraySort(groupUniqArrayIf(lower(trim(ad_group_criterion_keyword_text)), toString({relevance}) = {below_average}))
            FROM {table}
            WHERE toString(ad_group_criterion_status) = 'ENABLED' AND trim(ad_group_criterion_keyword_text) != ''
            GROUP BY ad_group_id
            HAVING countIf(toString({ctr}) = {below_average} OR toString({relevance}) = {below_average}) > 0
            """,
            table,
            ctr=self._field(table, "ad_group_criterion_quality_info_search_predicted_ctr"),
            relevance=self._field(table, "ad_group_criterion_quality_info_creative_quality_score"),
            below_average=ast.Constant(value=BELOW_AVERAGE),
        )
        return {row[0]: BelowAverageKeywords(ctr=tuple(row[1]), relevance=tuple(row[2])) for row in rows}

    def _policy_ads(self, source: MarketingAnalyticsRecommendationsSource) -> list[PolicyAds]:
        if not source.adTable or not self._readable(source.adTable):
            return []
        # Counted in the query, so the row limit on the ad list never cuts a campaign's totals.
        rows = self._select(
            """
            SELECT toString(campaign_id), countIf({status} = {disapproved}), countIf(has({limited}, {status}))
            FROM {table}
            WHERE ad_group_ad_status = 'ENABLED'
            GROUP BY campaign_id
            HAVING countIf({status} = {disapproved}) + countIf(has({limited}, {status})) > 0
            """,
            source.adTable,
            status=self._field(source.adTable, "ad_group_ad_policy_summary_approval_status"),
            disapproved=ast.Constant(value=DISAPPROVED),
            limited=ast.Array(exprs=[ast.Constant(value=status) for status in sorted(LIMITED_APPROVALS)]),
        )
        return [PolicyAds(campaign_id=row[0], disapproved=int(row[1]), limited=int(row[2])) for row in rows]

    def _flagged_ads(self, source: MarketingAnalyticsRecommendationsSource) -> list[FlaggedAd]:
        if not source.adTable or not self._readable(source.adTable):
            return []
        status = self._field(source.adTable, "ad_group_ad_policy_summary_approval_status")
        ad_id = self._field(source.adTable, "ad_group_ad_ad_id")
        rows = self._select(
            f"""
            SELECT toString(campaign_id), toString({{ad_id}}), {{headlines}}, {{plain}}, {{policy_topics}}
            FROM {{table}}
            WHERE ad_group_ad_status = 'ENABLED' AND ({{status}} = {{disapproved}} OR has({{limited}}, {{status}}))
            ORDER BY campaign_id, {{status}} != {{disapproved}}, {{ad_id}}
            LIMIT {FLAGGED_ADS_PER_CAMPAIGN} BY campaign_id
            LIMIT {ROW_LIMIT}
            """,
            source.adTable,
            status=status,
            ad_id=ad_id,
            headlines=self._field(source.adTable, "ad_group_ad_ad_responsive_search_ad_headlines"),
            plain=ast.Array(exprs=[self._field(source.adTable, field) for field in PLAIN_AD_TEXT_FIELDS]),
            policy_topics=self._field(source.adTable, "ad_group_ad_policy_summary_policy_topic_entries"),
            disapproved=ast.Constant(value=DISAPPROVED),
            limited=ast.Array(exprs=[ast.Constant(value=status) for status in sorted(LIMITED_APPROVALS)]),
        )
        return [
            FlaggedAd(
                campaign_id=row[0],
                ad_id=row[1] or "",
                headline=next(iter((*_asset_texts(row[2]), *(text for text in row[3] if text))), ""),
                policy_topics=_policy_topics(row[4]),
            )
            for row in rows
        ]

    def _organic_queries(self, source: MarketingAnalyticsRecommendationsSource) -> list[OrganicQueryStats]:
        if not source.queryTable or not self._readable(source.queryTable):
            return []
        rows = self._select(
            f"""
            SELECT lower(trim(query)) AS q, sum(clicks), sum(impressions),
                sum(position * impressions) / nullIf(sum(impressions), 0)
            FROM {{table}}
            WHERE toDate(date) >= toDate({{date_from}}) AND toDate(date) <= toDate({{date_to}}) AND notEmpty(q)
            GROUP BY q
            ORDER BY sum(impressions) DESC
            LIMIT {ROW_LIMIT}
            """,
            source.queryTable,
        )
        return [
            OrganicQueryStats(
                query=row[0], clicks=float(row[1] or 0), impressions=float(row[2] or 0), position=float(row[3] or 0)
            )
            for row in rows
            if row[2]
        ]

    def _ranking_pages(self, source: MarketingAnalyticsRecommendationsSource) -> list[RankingPage]:
        if not source.queryPageTable or not self._readable(source.queryPageTable):
            return []
        rows = self._select(
            f"""
            SELECT q, argMax(page, page_impressions), max(page_impressions)
            FROM (
                SELECT lower(trim(query)) AS q, page, sum(impressions) AS page_impressions
                FROM {{table}}
                WHERE toDate(date) >= toDate({{date_from}}) AND toDate(date) <= toDate({{date_to}})
                    AND notEmpty(q) AND notEmpty(page)
                GROUP BY q, page
            )
            GROUP BY q
            ORDER BY max(page_impressions) DESC
            LIMIT {ROW_LIMIT}
            """,
            source.queryPageTable,
        )
        return [RankingPage(query=row[0], page=row[1], impressions=float(row[2] or 0)) for row in rows]

    def _site_urls(self, source: MarketingAnalyticsRecommendationsSource) -> list[str]:
        if not source.sitesTable or not self._readable(source.sitesTable):
            return []
        return [row[0] for row in self._select("SELECT site_url FROM {table} LIMIT 10", source.sitesTable) if row[0]]

    def _days_with_data(self, source: MarketingAnalyticsRecommendationsSource) -> int | None:
        # A source that started syncing inside the range has fewer days of spend, and monthly figures must use them.
        if not source.campaignStatsTable or not self._readable(source.campaignStatsTable):
            return None
        rows = self._select(
            """
            SELECT count(DISTINCT toDate(segments_date)) FROM {table}
            WHERE toDate(segments_date) >= toDate({date_from}) AND toDate(segments_date) <= toDate({date_to})
            """,
            source.campaignStatsTable,
        )
        return int(rows[0][0]) if rows and rows[0][0] else None

    def _currency(self, source: MarketingAnalyticsRecommendationsSource) -> str | None:
        # campaign_stats carries the account currency like the other marketing queries read it; the customer
        # table is only a fallback for stats synced before that column existed.
        for table in (source.campaignStatsTable, source.customerTable):
            if not table or not self._readable(table) or not self._has_field(table, "customer_currency_code"):
                continue
            rows = self._select(
                "SELECT upper(customer_currency_code) FROM {table} "
                "WHERE length(coalesce(customer_currency_code, '')) > 0 LIMIT 1",
                table,
            )
            if rows and rows[0][0]:
                return rows[0][0]
        return None


def _posthog_conversions_failed() -> PostHogConversions:
    return PostHogConversions(
        by_campaign=None,
        gap=MarketingAnalyticsRecommendationsDataGapKind.POSTHOG_CONVERSIONS_FAILED,
        gap_message=POSTHOG_CONVERSIONS_FAILED_GAP,
    )


def _setting(value: str | None) -> bool | None:
    return {"true": True, "false": False}.get((value or "").lower())


def _unmatched_campaigns(matched_conversions: float, unmatched: dict[str, float]) -> tuple[str, ...]:
    # An empty utm_campaign names nothing to map, and a few stray conversions must not block every campaign.
    named = {campaign: conversions for campaign, conversions in unmatched.items() if campaign.strip()}
    total = sum(named.values())
    if total < UNMATCHED_MIN_SHARE * (matched_conversions + total):
        return ()
    return tuple(sorted(named, key=lambda campaign: -named[campaign]))


def _conversion_source(posthog: PostHogConversions | None) -> MarketingAnalyticsRecommendationsConversionSource:
    if posthog is None or posthog.by_campaign is None:
        return MarketingAnalyticsRecommendationsConversionSource(
            kind=MarketingAnalyticsRecommendationsConversionSourceKind.GOOGLE_ADS, goalNames=[]
        )
    return MarketingAnalyticsRecommendationsConversionSource(
        kind=MarketingAnalyticsRecommendationsConversionSourceKind.POSTHOG, goalNames=list(posthog.counted_goals)
    )


def _posthog_gaps(posthog: PostHogConversions) -> list[MarketingAnalyticsRecommendationsDataGap]:
    gaps = []
    if posthog.gap and posthog.gap_message:
        gaps.append(MarketingAnalyticsRecommendationsDataGap(kind=posthog.gap, message=posthog.gap_message))
    if posthog.skipped_goals:
        gaps.append(
            MarketingAnalyticsRecommendationsDataGap(
                kind=MarketingAnalyticsRecommendationsDataGapKind.POSTHOG_CONVERSION_GOALS_UNUSABLE,
                message="CPAs count only the marked goals that can be counted: " + " ".join(posthog.skipped_goals),
            )
        )
    if posthog.unmatched_campaigns:
        count = len(posthog.unmatched_campaigns)
        # Anyone who can send events sets utm_campaign, and data gaps reach PostHog AI, so the message names no value.
        gaps.append(
            MarketingAnalyticsRecommendationsDataGap(
                kind=MarketingAnalyticsRecommendationsDataGapKind.POSTHOG_CAMPAIGNS_UNMATCHED,
                message=f"PostHog conversions from {count} utm_campaign value{'s' if count != 1 else ''} match no "
                "Google Ads campaign, so campaigns without PostHog conversions are not judged by CPA. The UTM audit "
                "lists them; map each one to its campaign in campaign name mappings.",
            )
        )
    return gaps


def _recommendation_source(source_type: str, tables: dict[str, str]) -> MarketingAnalyticsRecommendationsSource | None:
    if source_type == "GoogleAds":
        if "campaign" not in tables or "campaign_stats" not in tables:
            return None
        return MarketingAnalyticsRecommendationsSource(
            sourceType=MarketingAnalyticsRecommendationsSourceType.GOOGLE_ADS,
            campaignTable=tables["campaign"],
            campaignStatsTable=tables["campaign_stats"],
            campaignImpressionShareTable=tables.get("campaign_impression_share_stats"),
            customerTable=tables.get("customer"),
            searchTermTable=tables.get("search_term_stats"),
            searchTermKeywordTable=tables.get("search_term_keyword_stats"),
            adTable=tables.get("ad"),
            adGroupTable=tables.get("ad_group"),
            adGroupStatsTable=tables.get("ad_group_stats"),
            keywordTable=tables.get("keyword"),
            recommendationSubscriptionTable=tables.get("recommendation_subscription"),
            customerAssetTable=tables.get("customer_asset"),
            campaignAssetTable=tables.get("campaign_asset"),
            campaignCriterionTable=tables.get("campaign_criterion"),
            adGroupCriterionTable=tables.get("ad_group_criterion"),
            performanceMaxSearchTermTable=tables.get("performance_max_search_term_stats"),
            campaignConversionActionTable=tables.get("campaign_conversion_action_stats"),
            searchTermConversionActionTable=tables.get("search_term_conversion_action_stats"),
        )
    query_table = tables.get("search_analytics_by_query") or tables.get("search_analytics_by_query_page")
    if query_table is None:
        return None
    return MarketingAnalyticsRecommendationsSource(
        sourceType=MarketingAnalyticsRecommendationsSourceType.GOOGLE_SEARCH_CONSOLE,
        queryTable=query_table,
        queryPageTable=tables.get("search_analytics_by_query_page"),
        sitesTable=tables.get("sites"),
    )


class _TextAsset(BaseModel):
    text: str = ""


class _TextList(BaseModel):
    texts: list[str] = []


class _PolicyEvidence(BaseModel):
    textList: _TextList | None = None


class _PolicyTopicEntry(BaseModel):
    topic: str
    type: str | None = None
    evidences: list[_PolicyEvidence] = []


def _json_messages[M: BaseModel](value: str | None, model: type[M]) -> list[M]:
    # The sync stores a repeated message field as a JSON list of JSON messages. A message that doesn't validate is skipped.
    try:
        items = json.loads(value) if value else []
    except ValueError:
        return []
    messages = []
    for item in items if isinstance(items, list) else []:
        try:
            messages.append(model.model_validate_json(item) if isinstance(item, str) else model.model_validate(item))
        except ValidationError:
            continue
    return messages


def _asset_texts(value: str | None) -> tuple[str, ...]:
    return tuple(asset.text for asset in _json_messages(value, _TextAsset) if asset.text)


def _policy_topics(value: str | None) -> tuple[PolicyTopic, ...]:
    return tuple(
        PolicyTopic(
            topic=entry.topic,
            type=entry.type or "",
            texts=tuple(
                text for evidence in entry.evidences if evidence.textList for text in evidence.textList.texts if text
            ),
        )
        for entry in _json_messages(value, _PolicyTopicEntry)
        if entry.topic
    )


def _json_strings(value: str | None) -> tuple[str, ...]:
    try:
        parsed = json.loads(value) if value else []
    except ValueError:
        return ()
    return tuple(item for item in parsed if isinstance(item, str) and item) if isinstance(parsed, list) else ()


def _parse_reasons(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    try:
        parsed = json.loads(value)
    except ValueError:
        return tuple(part.strip(" '\"") for part in value.strip("[]").split(",") if part.strip(" '\""))
    return tuple(str(reason) for reason in parsed) if isinstance(parsed, list) else ()
