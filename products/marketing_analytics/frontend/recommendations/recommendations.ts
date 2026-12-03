import { RecommendationsShownState } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsLogic'
import { marketingSourceName } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/utils'

import {
    MarketingAnalyticsRecommendation,
    MarketingAnalyticsRecommendationResolution,
    MarketingAnalyticsRecommendationCpaBenchmarkSource,
    MarketingAnalyticsRecommendationDetectedChange,
    MarketingAnalyticsRecommendationRule,
    MarketingAnalyticsRecommendationsConversionSource,
    MarketingAnalyticsRecommendationsDataGap,
    MarketingAnalyticsRecommendationsDataGapKind,
    MarketingAnalyticsRecommendationsSource,
} from '~/queries/schema/schema-general'
import { ExternalDataSource } from '~/types'

export const RECOMMENDATIONS_QUERY_KEY = 'marketing-recommendations'

export const RECOMMENDATION_RULE_LABELS: Record<MarketingAnalyticsRecommendationRule, string> = {
    budget_constrained: 'Limited by budget',
    brand_leak: 'Brand searches',
    scale_campaign: 'Room to grow',
    review_campaign: 'High cost per conversion',
    policy_limited: 'Ads limited by policy',
    brand_overlap: 'Brand overlap',
    content_gap: 'Content gap',
    keyword_gap: 'Keyword gap',
    spend_without_conversions: 'Spend without conversions',
    striking_distance: 'Striking distance',
    keyword_tracking: 'Keyword tracking',
    conversion_mismatch: 'Conversion counts differ',
    search_settings: 'Search campaign settings',
    ad_copy: 'Ad copy',
    auto_apply: 'Auto-applied recommendations',
    ad_assets: 'Sitelinks and callouts',
    review_ad_group: 'High cost per conversion in an ad group',
    blocked_keywords: 'Keywords blocked by negatives',
    existing_customers: 'Existing customers clicking ads',
}

export const RECOMMENDATION_RULE_DESCRIPTIONS: Record<MarketingAnalyticsRecommendationRule, string> = {
    budget_constrained:
        'Conversions cost no more than the benchmark CPA, but Google Ads limits the campaign by budget and suggests a higher one. Skipped when its extra spend over the previous period bought Google Ads conversions at more than 1.5 times its average Google Ads cost.',
    brand_leak: 'Campaigns that are not about your brand spend on searches for your brand name.',
    scale_campaign:
        'Conversions cost less than the benchmark CPA, but the campaign loses impressions to budget or ad rank. Skipped when its extra spend over the previous period bought Google Ads conversions at more than 1.5 times its average Google Ads cost.',
    review_campaign: 'Conversions cost much more than the benchmark CPA.',
    policy_limited: 'Google limits some ads in these campaigns for policy reasons, so they show less often.',
    brand_overlap: 'You pay for brand searches where your site already ranks in the top 3 organically.',
    content_gap: 'Searches that convert cheaply in ads, where your site ranks below position 10 or not at all.',
    keyword_gap:
        'Popular organic searches you do not bid on. Each one is a variant of a search that converts in your ads, or ranks on a page your ads link to.',
    spend_without_conversions: 'Search terms that cost at least twice the benchmark CPA and never converted.',
    striking_distance: 'Searches where your site ranks between positions 5 and 20. The top 3 gets most of the clicks.',
    keyword_tracking:
        'Visits from your Google Ads clicks have no utm_term, so conversion goals cannot be tied to the keyword that brought them.',
    conversion_mismatch:
        'Google Ads counts at least 3 times the conversions your PostHog goals count, because it may count other actions, or PostHog may not tie the visits to your campaigns.',
    search_settings:
        'Search campaigns that spend on search partners or the Display Network at 1.5 times or more the cost per conversion on Google Search, or that can show ads to people outside their locations.',
    ad_copy:
        'Search ad groups with at least 1% of spend that have no enabled responsive search ad, that have keywords Google rates below average for expected click-through rate or ad relevance, or, with 1,000 or more impressions a month, fewer than 2 ads rated Good or Excellent for ad strength.',
    auto_apply: 'Google Ads accounts with spend that apply at least one type of Google recommendation without review.',
    ad_assets:
        'Search campaigns with at least 1% of Search spend that have fewer than 4 sitelinks or 4 callouts at the campaign or account level.',
    review_ad_group:
        'Search ad groups with at least 1% of spend whose cost per Google Ads conversion is 2 times or more their target CPA or, without one, the rest of their campaign.',
    blocked_keywords:
        'Active Search campaigns with enabled keywords that a negative keyword in the same campaign or ad group blocks for searches of their own text.',
    existing_customers:
        'Google Ads accounts where 5% or more of visits from ads come from people who already completed a goal set to count as customer.',
}

// Completes "Benchmark $40, ...".
export const BENCHMARK_SOURCE_LABELS: Record<MarketingAnalyticsRecommendationCpaBenchmarkSource, string> = {
    target_cpa: "the campaign's target CPA",
    campaign: "the campaign's non-brand CPA",
    team_target: 'your target CPA',
    account: "the account's non-brand CPA",
}

export const BENCHMARK_SOURCE_DESCRIPTIONS: Record<MarketingAnalyticsRecommendationCpaBenchmarkSource, string> = {
    target_cpa: 'The target CPA this campaign bids to in Google Ads.',
    campaign: 'This campaign has enough conversions in the selected dates to compare its search terms with it.',
    team_target: 'The target CPA saved for this ad account, compared with non-brand cost per conversion.',
    account:
        'The cost per conversion of your non-brand Search campaigns, or of every non-brand campaign if you have no Search campaigns. Brand searches cost less, so they are left out.',
}

export type RecommendationCategory = 'waste' | 'grow' | 'organic' | 'fix' | 'keep' | 'minor'

const RULE_CATEGORIES: Record<
    MarketingAnalyticsRecommendationRule,
    Exclude<RecommendationCategory, 'keep' | 'minor'>
> = {
    spend_without_conversions: 'waste',
    brand_leak: 'waste',
    review_campaign: 'waste',
    brand_overlap: 'waste',
    budget_constrained: 'grow',
    scale_campaign: 'grow',
    keyword_gap: 'grow',
    content_gap: 'organic',
    striking_distance: 'organic',
    policy_limited: 'fix',
    keyword_tracking: 'fix',
    conversion_mismatch: 'fix',
    search_settings: 'waste',
    ad_copy: 'fix',
    auto_apply: 'fix',
    ad_assets: 'fix',
    review_ad_group: 'waste',
    blocked_keywords: 'fix',
    existing_customers: 'waste',
}

export const RECOMMENDATION_CATEGORY_LABELS: Record<RecommendationCategory, string> = {
    waste: 'Cut wasted spend',
    grow: 'Grow',
    organic: 'Improve organic search',
    fix: 'Fix issues',
    keep: 'Keep doing',
    minor: 'Under 1% of spend',
}

function groupCategory(group: RecommendationGroup): RecommendationCategory {
    // "Under 1% of spend" is about spend to cut, so a rule that only says to keep spending is not minor.
    if (group.keepOnly) {
        return 'keep'
    }
    return group.minor ? 'minor' : RULE_CATEGORIES[group.rule]
}

export interface RecommendationSection {
    category: RecommendationCategory
    groups: RecommendationGroup[]
}

export function sectionRecommendations(groups: RecommendationGroup[]): RecommendationSection[] {
    return (Object.keys(RECOMMENDATION_CATEGORY_LABELS) as RecommendationCategory[])
        .map((category) => ({
            category,
            groups: groups.filter((group) => groupCategory(group) === category),
        }))
        .filter((section) => section.groups.length > 0)
}

export const IMPACT_DIRECTION_LABELS: Record<MarketingAnalyticsRecommendation['impactDirection'], string> = {
    save: 'Save',
    gain: 'Gain',
    invest: 'Invest up to',
    keep: 'Keep spending',
}

export const IMPACT_DIRECTION_DESCRIPTIONS: Record<MarketingAnalyticsRecommendation['impactDirection'], string> = {
    save: 'Spend you can cut each month',
    gain: 'Value you can add each month, from more conversions or organic clicks',
    invest: 'Extra spend these recommendations suggest each month, at most',
    keep: 'Spend these recommendations advise you to keep each month',
}

const DIRECTION_ORDER: MarketingAnalyticsRecommendation['impactDirection'][] = ['save', 'gain', 'invest', 'keep']

export interface RecommendationTotal {
    direction: MarketingAnalyticsRecommendation['impactDirection']
    currency: string | null
    amount: number
}

export interface RecommendationGroup {
    rule: MarketingAnalyticsRecommendationRule
    level: MarketingAnalyticsRecommendation['level']
    recommendations: MarketingAnalyticsRecommendation[]
    // Every row of the rule is minor, resolved ones included, so resolving rows never moves the rule to another section.
    minor: boolean
    keepOnly: boolean
}

export const RECOMMENDATIONS_PAGE_SIZE = 20

export function impactColumnTitle(keepOnly: boolean): string {
    return keepOnly ? 'Spend' : 'Impact'
}

// Accounts can use different currencies, so amounts only add up within one currency.
export function sumImpact(recommendations: MarketingAnalyticsRecommendation[]): RecommendationTotal[] {
    const totals = new Map<string, RecommendationTotal>()
    for (const recommendation of recommendations) {
        if (recommendation.impact == null) {
            continue
        }
        const currency = recommendation.currency ?? null
        const key = `${recommendation.impactDirection}|${currency}`
        const total = totals.get(key) ?? { direction: recommendation.impactDirection, currency, amount: 0 }
        total.amount += recommendation.impact
        totals.set(key, total)
    }
    return [...totals.values()].sort(
        (a, b) => DIRECTION_ORDER.indexOf(a.direction) - DIRECTION_ORDER.indexOf(b.direction)
    )
}

// Resolutions made in this session, by recommendation key. Null means restored.
export type ResolutionOverrides = Record<string, MarketingAnalyticsRecommendationResolution | null>

// A dismissal, an applied mark or a restore shows at once, without waiting for the query to run again.
export function withResolutionOverrides(
    recommendations: MarketingAnalyticsRecommendation[],
    overrides: ResolutionOverrides
): MarketingAnalyticsRecommendation[] {
    return recommendations.map((recommendation) =>
        recommendation.key in overrides
            ? { ...recommendation, resolution: overrides[recommendation.key] }
            : recommendation
    )
}

function sameResolution(
    a: MarketingAnalyticsRecommendationResolution | null | undefined,
    b: MarketingAnalyticsRecommendationResolution | null | undefined
): boolean {
    return !a || !b ? !a === !b : a.id === b.id && a.resolution === b.resolution
}

// A query that started before a resolution can finish after it, so an override stays until a response agrees with it.
export function reconcileResolutionOverrides(
    overrides: ResolutionOverrides,
    recommendations: MarketingAnalyticsRecommendation[]
): ResolutionOverrides {
    const byKey = new Map(recommendations.map((recommendation) => [recommendation.key, recommendation]))
    return Object.fromEntries(
        Object.entries(overrides).filter(([key, override]) => {
            const recommendation = byKey.get(key)
            return !!recommendation && !sameResolution(recommendation.resolution, override)
        })
    )
}

export const DETECTED_CHANGE_DESCRIPTIONS: Record<MarketingAnalyticsRecommendationDetectedChange, string> = {
    negative_keyword: 'Google Ads lists this search as a negative keyword.',
    brand_negative: 'Google Ads lists your brand as a negative keyword.',
    keyword_added: 'Google Ads lists this search as a keyword in an active Search campaign.',
}

export function isResolved(recommendation: MarketingAnalyticsRecommendation): boolean {
    return !!recommendation.resolution || !!recommendation.detectedChange
}

export function unresolved(recommendations: MarketingAnalyticsRecommendation[]): MarketingAnalyticsRecommendation[] {
    return recommendations.filter((recommendation) => !isResolved(recommendation))
}

export function resolved(recommendations: MarketingAnalyticsRecommendation[]): MarketingAnalyticsRecommendation[] {
    return recommendations.filter(isResolved)
}

export interface RecommendationsLoadStatus {
    sourcesLoading: boolean
    responseLoading: boolean
    responseError: boolean
    connectedSourceCount: number
    selectedSourceCount: number
    hasRecommendations: boolean
}

export function recommendationsShownState(status: RecommendationsLoadStatus): RecommendationsShownState | null {
    const hasSelectedSource = status.selectedSourceCount > 0
    if (hasSelectedSource && !status.responseError && status.hasRecommendations) {
        return 'recommendations'
    }
    if (status.sourcesLoading || (status.responseLoading && hasSelectedSource)) {
        return null
    }
    if (status.connectedSourceCount === 0) {
        return 'no_connected_source'
    }
    if (!hasSelectedSource) {
        return 'no_selected_source'
    }
    return status.responseError ? 'error' : 'empty'
}

type Direction = MarketingAnalyticsRecommendation['impactDirection']

// These rules move a whole campaign's spend, so other recommendations on the same campaign overlap with them.
const WHOLE_CAMPAIGN_RULES: Partial<Record<Direction, MarketingAnalyticsRecommendationRule[]>> = {
    save: ['review_campaign'],
    invest: ['scale_campaign', 'budget_constrained'],
}

function campaignOf(recommendation: MarketingAnalyticsRecommendation): string | null {
    return recommendation.level === 'campaign' ? recommendation.subject : (recommendation.campaign ?? null)
}

// The account-wide total, where overlapping recommendations on one campaign count once and "keep" stays out.
export function summarizeImpact(recommendations: MarketingAnalyticsRecommendation[]): RecommendationTotal[] {
    const byCampaign = new Map<string, { whole: number; rest: number; direction: Direction; currency: string | null }>()
    recommendations.forEach((recommendation, index) => {
        const { impact, impactDirection: direction } = recommendation
        if (!impact || direction === 'keep') {
            return
        }
        const currency = recommendation.currency ?? null
        const campaign = campaignOf(recommendation) ?? `#${index}`
        const key = `${direction}|${currency}|${campaign}`
        const bucket = byCampaign.get(key) ?? { whole: 0, rest: 0, direction, currency }
        if (WHOLE_CAMPAIGN_RULES[direction]?.includes(recommendation.rule)) {
            bucket.whole = Math.max(bucket.whole, impact)
        } else {
            bucket.rest += impact
        }
        byCampaign.set(key, bucket)
    })
    const totals = new Map<string, RecommendationTotal>()
    for (const { whole, rest, direction, currency } of byCampaign.values()) {
        // Reviewing a campaign covers every saving inside it; a budget raise and new keywords add up.
        const amount = direction === 'save' ? Math.max(whole, rest) : whole + rest
        const key = `${direction}|${currency}`
        const total = totals.get(key) ?? { direction, currency, amount: 0 }
        total.amount += amount
        totals.set(key, total)
    }
    return [...totals.values()].sort(
        (a, b) => DIRECTION_ORDER.indexOf(a.direction) - DIRECTION_ORDER.indexOf(b.direction)
    )
}

export function groupRecommendations(
    recommendations: MarketingAnalyticsRecommendation[],
    // Kept in the list with no rows, so resolving the last row of the open rule does not switch to another rule.
    keepRule: MarketingAnalyticsRecommendationRule | null
): RecommendationGroup[] {
    const byRule = new Map<MarketingAnalyticsRecommendationRule, MarketingAnalyticsRecommendation[]>()
    for (const recommendation of recommendations) {
        byRule.set(recommendation.rule, [...(byRule.get(recommendation.rule) ?? []), recommendation])
    }
    const groups = [...byRule.entries()].map(([rule, rows]) => ({
        rule,
        level: rows[0].level,
        recommendations: unresolved(rows),
        minor: rows.every((row) => row.minor),
        keepOnly: rows.every((row) => row.impactDirection === 'keep'),
    }))
    // The backend already orders rules by impact. Groups that only say "keep" need no action, so they go last.
    return [...groups.filter((group) => !group.keepOnly), ...groups.filter((group) => group.keepOnly)].filter(
        (group) => group.recommendations.length > 0 || group.rule === keepRule
    )
}

function syncedTable(source: ExternalDataSource, name: string): string | undefined {
    const schema = source.schemas.find((schema) => schema.name === name)
    if (!schema?.should_sync || !schema.table) {
        return undefined
    }
    return schema.table.hogql_name ?? schema.table.name
}

export interface RecommendationDataGap {
    sourceId: string
    sourceName: string
    table: string
    // Completes "Turn on <table> to ...".
    purpose: string
    rules: MarketingAnalyticsRecommendationRule[]
}

const DATA_GAP_TABLES: Omit<RecommendationDataGap, 'sourceId' | 'sourceName'>[] = [
    {
        table: 'search_term_stats',
        purpose: 'get recommendations about the searches that trigger your ads.',
        rules: [
            'brand_leak',
            'brand_overlap',
            'content_gap',
            'keyword_gap',
            'spend_without_conversions',
            'striking_distance',
        ],
    },
    {
        table: 'search_term_keyword_stats',
        purpose: 'see which keyword matched each search term that wastes spend.',
        rules: ['spend_without_conversions'],
    },
    {
        table: 'ad',
        purpose:
            'find search terms that waste spend and do not match your ad copy, organic searches that rank on pages your ads link to, count the ads limited by policy, and check the ad strength of responsive search ads.',
        rules: ['spend_without_conversions', 'keyword_gap', 'policy_limited', 'ad_copy'],
    },
    {
        table: 'ad_group',
        purpose: 'find Search ad groups with weak ads or a high cost per conversion, and skip paused ones.',
        rules: ['ad_copy', 'review_ad_group', 'blocked_keywords'],
    },
    {
        table: 'ad_group_stats',
        purpose: 'measure the spend and conversions of each ad group.',
        rules: ['ad_copy', 'review_ad_group'],
    },
    {
        table: 'keyword',
        purpose:
            'find ad groups whose keywords Google rates below average for expected click-through rate or ad relevance, and keywords that negatives block.',
        rules: ['ad_copy', 'blocked_keywords'],
    },
    {
        table: 'recommendation_subscription',
        purpose: 'see which Google recommendations the account applies without review.',
        rules: ['auto_apply'],
    },
    {
        table: 'customer_asset',
        purpose: 'count the sitelinks and callouts linked to the whole account.',
        rules: ['ad_assets'],
    },
    {
        table: 'campaign_asset',
        purpose: 'count the sitelinks and callouts linked to each campaign.',
        rules: ['ad_assets'],
    },
    {
        table: 'campaign_criterion',
        purpose: 'find campaign negative keywords that block your keywords.',
        rules: ['blocked_keywords'],
    },
    {
        table: 'ad_group_criterion',
        purpose: 'find ad group negative keywords that block your keywords.',
        rules: ['blocked_keywords'],
    },
    {
        table: 'campaign_impression_share_stats',
        purpose: 'tell budget limits from ad rank limits.',
        rules: ['budget_constrained', 'scale_campaign'],
    },
]

interface SearchConsoleDataGapTable extends Omit<RecommendationDataGap, 'sourceId' | 'sourceName'> {
    // A table that carries the same data, so this one is not missing while that one syncs.
    coveredBy?: string
}

const SEARCH_CONSOLE_DATA_GAP_TABLES: SearchConsoleDataGapTable[] = [
    {
        table: 'search_analytics_by_query',
        coveredBy: 'search_analytics_by_query_page',
        purpose: 'compare the searches you pay for with your organic rankings.',
        rules: ['brand_leak', 'brand_overlap', 'content_gap', 'keyword_gap', 'striking_distance'],
    },
    {
        table: 'search_analytics_by_query_page',
        purpose: 'name the page that ranks for each organic search.',
        rules: ['content_gap', 'keyword_gap', 'striking_distance'],
    },
    {
        table: 'sites',
        purpose: 'recognize searches for your brand from your site address.',
        rules: ['brand_leak', 'brand_overlap'],
    },
]

function hasAdsSource(sources: ExternalDataSource[]): boolean {
    return sources.some((source) => source.source_type === 'GoogleAds' && !!recommendationsSource(source))
}

function dataGapTables(source: ExternalDataSource): SearchConsoleDataGapTable[] {
    if (source.source_type === 'GoogleAds') {
        return recommendationsSource(source) ? DATA_GAP_TABLES : []
    }
    return source.source_type === 'GoogleSearchConsole' ? SEARCH_CONSOLE_DATA_GAP_TABLES : []
}

function syncs(source: ExternalDataSource, table: string | undefined): boolean {
    return !!source.schemas.find((schema) => schema.name === table)?.should_sync
}

// Tables the selected sources could turn on to get more or better recommendations. A table that is on but has
// not synced yet, or that the source does not list, gives the person nothing to do, so it is left out.
// Every rule starts from an ad account, so without one no table adds a recommendation.
export function recommendationDataGaps(sources: ExternalDataSource[]): RecommendationDataGap[] {
    if (!hasAdsSource(sources)) {
        return []
    }
    return sources.flatMap((source) =>
        dataGapTables(source)
            .filter(
                (gap) =>
                    source.schemas.some((schema) => schema.name === gap.table) &&
                    !syncs(source, gap.table) &&
                    !syncs(source, gap.coveredBy)
            )
            .map(({ table, purpose, rules }) => ({
                table,
                purpose,
                rules,
                sourceId: source.id,
                sourceName: marketingSourceName(source),
            }))
    )
}

export const SEARCH_CONSOLE_MISSING_MESSAGE =
    'Connect Google Search Console to compare the searches you pay for with your organic rankings.'

// A connected source the person filtered out is their choice.
export function searchConsoleMissing(sources: ExternalDataSource[], connectedSourceTypes: string[]): boolean {
    return hasAdsSource(sources) && !connectedSourceTypes.includes('GoogleSearchConsole')
}

export type DataGapNavigation = 'edit_conversion_goals' | 'edit_target_cpa' | 'open_utm_audit'

const SERVER_DATA_GAP_ACTIONS: Record<
    MarketingAnalyticsRecommendationsDataGapKind,
    'manage_source' | DataGapNavigation | null
> = {
    conversion_action_tables_not_synced: 'manage_source',
    performance_max_search_terms_count_primary_conversions: null,
    hidden_search_spend: null,
    posthog_conversions_not_ready: null,
    posthog_conversion_goals_unusable: 'edit_conversion_goals',
    // It also covers a truncated result, which no goal edit fixes.
    posthog_conversions_failed: null,
    posthog_campaigns_unmatched: 'open_utm_audit',
    team_target_cpa_mismatch: 'edit_target_cpa',
}

export type ServerDataGap = { kind: MarketingAnalyticsRecommendationsDataGapKind; message: string } & (
    | { action: 'manage_source'; sourceId: string; sourceName: string }
    | { action: DataGapNavigation | null; sourceName: string | null }
)

export function serverDataGaps(
    gaps: MarketingAnalyticsRecommendationsDataGap[],
    selectedSources: ExternalDataSource[],
    utmAuditEnabled: boolean
): ServerDataGap[] {
    return gaps.map((gap) => {
        const source = gap.campaignTable
            ? selectedSources.find((source) => recommendationsSource(source)?.campaignTable === gap.campaignTable)
            : undefined
        const sourceName = source ? marketingSourceName(source) : null
        const action = SERVER_DATA_GAP_ACTIONS[gap.kind]
        if (action === 'manage_source' && source && sourceName) {
            return { kind: gap.kind, message: gap.message, action, sourceId: source.id, sourceName }
        }
        const reachable =
            action === 'edit_conversion_goals' ||
            action === 'edit_target_cpa' ||
            (action === 'open_utm_audit' && utmAuditEnabled)
        return { kind: gap.kind, message: gap.message, action: reachable ? action : null, sourceName }
    })
}

export function conversionSourceLabel(source: MarketingAnalyticsRecommendationsConversionSource): string {
    return source.kind === 'posthog'
        ? `CPAs from your PostHog goals: ${source.goalNames.join(', ')}`
        : 'CPAs from Google Ads conversions'
}

export function recommendationsSource(source: ExternalDataSource): MarketingAnalyticsRecommendationsSource | null {
    if (source.source_type === 'GoogleAds') {
        const campaignTable = syncedTable(source, 'campaign')
        const campaignStatsTable = syncedTable(source, 'campaign_stats')
        if (!campaignTable || !campaignStatsTable) {
            return null
        }
        return {
            sourceType: 'GoogleAds',
            campaignTable,
            campaignStatsTable,
            campaignImpressionShareTable: syncedTable(source, 'campaign_impression_share_stats'),
            customerTable: syncedTable(source, 'customer'),
            searchTermTable: syncedTable(source, 'search_term_stats'),
            searchTermKeywordTable: syncedTable(source, 'search_term_keyword_stats'),
            performanceMaxSearchTermTable: syncedTable(source, 'performance_max_search_term_stats'),
            adTable: syncedTable(source, 'ad'),
            adGroupTable: syncedTable(source, 'ad_group'),
            adGroupStatsTable: syncedTable(source, 'ad_group_stats'),
            keywordTable: syncedTable(source, 'keyword'),
            recommendationSubscriptionTable: syncedTable(source, 'recommendation_subscription'),
            customerAssetTable: syncedTable(source, 'customer_asset'),
            campaignAssetTable: syncedTable(source, 'campaign_asset'),
            campaignCriterionTable: syncedTable(source, 'campaign_criterion'),
            adGroupCriterionTable: syncedTable(source, 'ad_group_criterion'),
        }
    }
    if (source.source_type === 'GoogleSearchConsole') {
        const queryTable =
            syncedTable(source, 'search_analytics_by_query') ?? syncedTable(source, 'search_analytics_by_query_page')
        if (!queryTable) {
            return null
        }
        return {
            sourceType: 'GoogleSearchConsole',
            queryTable,
            queryPageTable: syncedTable(source, 'search_analytics_by_query_page'),
            sitesTable: syncedTable(source, 'sites'),
        }
    }
    return null
}
