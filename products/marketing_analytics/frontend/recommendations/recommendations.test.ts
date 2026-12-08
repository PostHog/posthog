import { MarketingAnalyticsRecommendation } from '~/queries/schema/schema-general'
import { ExternalDataSource } from '~/types'

import {
    RecommendationsLoadStatus,
    ResolutionOverrides,
    groupRecommendations,
    reconcileResolutionOverrides,
    recommendationDataGaps,
    recommendationsShownState,
    recommendationsSource,
    searchConsoleMissing,
    sectionRecommendations,
    serverDataGaps,
    summarizeImpact,
    unresolved,
    withResolutionOverrides,
} from './recommendations'

const DISMISSED = { id: 'r1', resolution: 'dismissed' as const, resolved_at: '2026-11-01T00:00:00Z' }

function recommendation(overrides: Partial<MarketingAnalyticsRecommendation>): MarketingAnalyticsRecommendation {
    return {
        rule: 'spend_without_conversions',
        level: 'search_term',
        subject: 'term',
        identity: {
            rule: 'spend_without_conversions',
            source_type: 'google_ads',
            customer_id: '111',
            campaign_id: '',
            subject: 'term',
        },
        key: 'key-term',
        action: 'Add it as a negative',
        reason: 'No conversions',
        impact: 100,
        impactDirection: 'save',
        impactType: 'measured',
        currency: 'USD',
        ...overrides,
    }
}

function googleAdsSource(id: string, prefix: string, tables: Record<string, boolean> = {}): ExternalDataSource {
    const schema = (name: string, should_sync: boolean = true): ExternalDataSource['schemas'][number] =>
        ({
            name,
            should_sync,
            table: should_sync ? { name: `${prefix}.google_ads.${name}` } : null,
        }) as ExternalDataSource['schemas'][number]
    return {
        id,
        prefix,
        source_type: 'GoogleAds',
        schemas: [
            schema('campaign'),
            schema('campaign_stats'),
            ...Object.entries(tables).map(([name, synced]) => schema(name, synced)),
        ],
    } as ExternalDataSource
}

function searchConsoleSource(tables: Record<string, boolean>): ExternalDataSource {
    return {
        id: 'organic',
        prefix: 'organic',
        source_type: 'GoogleSearchConsole',
        schemas: Object.entries(tables).map(([name, should_sync]) => ({
            name,
            should_sync,
            table: should_sync ? { name: `organic.${name}` } : null,
        })),
    } as ExternalDataSource
}

describe('recommendations', () => {
    describe('recommendationDataGaps', () => {
        const ads = googleAdsSource('ads', 'us')

        it.each([
            {
                name: 'lists the Search Console tables that are off',
                sources: [ads, searchConsoleSource({ search_analytics_by_query: true, sites: false })],
                expected: ['sites'],
            },
            {
                name: 'does not ask for the query table while the query and page table syncs',
                sources: [
                    ads,
                    searchConsoleSource({ search_analytics_by_query: false, search_analytics_by_query_page: true }),
                ],
                expected: [],
            },
            {
                name: 'asks for both query tables when neither syncs',
                sources: [
                    ads,
                    searchConsoleSource({ search_analytics_by_query: false, search_analytics_by_query_page: false }),
                ],
                expected: ['search_analytics_by_query', 'search_analytics_by_query_page'],
            },
            {
                name: 'does not ask for the ad group overview table while ad_group_stats syncs',
                sources: [googleAdsSource('ads', 'us', { ad_group_overview_stats: false, ad_group_stats: true })],
                expected: [],
            },
            {
                name: 'asks for the ad group overview table when neither ad group stats table syncs',
                sources: [googleAdsSource('ads', 'us', { ad_group_overview_stats: false, ad_group_stats: false })],
                expected: ['ad_group_overview_stats'],
            },
            {
                name: 'lists nothing without an ad account, because no rule runs',
                sources: [searchConsoleSource({ search_analytics_by_query: true, sites: false })],
                expected: [],
            },
        ])('$name', ({ sources, expected }) => {
            expect(recommendationDataGaps(sources).map((gap) => gap.table)).toEqual(expected)
        })
    })

    describe('recommendationsSource', () => {
        it.each([
            {
                name: 'reads the overview stats tables when they sync',
                tables: { campaign_overview_stats: true, ad_group_overview_stats: true, ad_group_stats: true },
                expected: ['us.google_ads.campaign_overview_stats', 'us.google_ads.ad_group_overview_stats'],
            },
            {
                name: 'falls back to the click type stats tables',
                tables: { campaign_overview_stats: false, ad_group_overview_stats: false, ad_group_stats: true },
                expected: ['us.google_ads.campaign_stats', 'us.google_ads.ad_group_stats'],
            },
        ])('$name', ({ tables, expected }) => {
            const source = recommendationsSource(googleAdsSource('ads', 'us', tables))
            expect(
                source?.sourceType === 'GoogleAds' ? [source.campaignStatsTable, source.adGroupStatsTable] : null
            ).toEqual(expected)
        })
    })

    describe('searchConsoleMissing', () => {
        const ads = googleAdsSource('ads', 'us')

        it.each([
            {
                name: 'an ad account with no Search Console connected',
                sources: [ads],
                connected: ['GoogleAds'],
                expected: true,
            },
            {
                name: 'a connected Search Console that the source filter left out',
                sources: [ads],
                connected: ['GoogleAds', 'GoogleSearchConsole'],
                expected: false,
            },
            { name: 'no ad account to compare with', sources: [], connected: [], expected: false },
        ])('$name', ({ sources, connected, expected }) => {
            expect(searchConsoleMissing(sources, connected)).toBe(expected)
        })
    })

    describe('serverDataGaps', () => {
        const sources = [googleAdsSource('source-a', 'us'), googleAdsSource('source-b', 'eu')]

        it.each([
            {
                name: 'a conversion action gap manages the ad account it names',
                gap: { kind: 'conversion_action_tables_not_synced' as const, campaignTable: 'eu.google_ads.campaign' },
                expected: { action: 'manage_source', sourceId: 'source-b', sourceName: 'eu' },
            },
            {
                name: 'a conversion action gap of an unselected account has nothing to manage',
                gap: { kind: 'conversion_action_tables_not_synced' as const, campaignTable: 'other.campaign' },
                expected: { action: null, sourceName: null },
            },
            {
                name: 'unmatched campaigns open the UTM audit',
                gap: { kind: 'posthog_campaigns_unmatched' as const },
                expected: { action: 'open_utm_audit', sourceName: null },
            },
        ])('$name', ({ gap, expected }) => {
            expect(serverDataGaps([{ ...gap, message: 'm' }], sources)).toEqual([
                { kind: gap.kind, message: 'm', ...expected },
            ])
        })
    })

    describe('groupRecommendations', () => {
        const rows = [
            recommendation({ rule: 'brand_overlap', key: 'keep', impactDirection: 'keep' }),
            recommendation({ key: 'a' }),
            recommendation({ key: 'b', resolution: DISMISSED }),
            recommendation({ rule: 'keyword_gap', key: 'c', resolution: DISMISSED }),
        ]

        it.each([
            {
                name: 'puts groups that only say keep last and leaves out resolved rows and fully resolved rules',
                keepRule: null,
                expected: [
                    ['spend_without_conversions', ['a']],
                    ['brand_overlap', ['keep']],
                ],
            },
            {
                name: 'keeps the open rule with no rows once all of it is resolved',
                keepRule: 'keyword_gap' as const,
                expected: [
                    ['spend_without_conversions', ['a']],
                    ['keyword_gap', []],
                    ['brand_overlap', ['keep']],
                ],
            },
        ])('$name', ({ keepRule, expected }) => {
            expect(
                groupRecommendations(rows, keepRule).map((group) => [
                    group.rule,
                    group.recommendations.map((row) => row.key),
                ])
            ).toEqual(expected)
        })
    })

    describe('sectionRecommendations', () => {
        const rows = [
            recommendation({ key: 'big', resolution: DISMISSED }),
            recommendation({ key: 'small', minor: true }),
            recommendation({ rule: 'keyword_gap', key: 'gap', minor: true, resolution: DISMISSED }),
            recommendation({ rule: 'policy_limited', key: 'policy', impact: null, minor: false }),
            recommendation({ rule: 'brand_overlap', key: 'overlap', impactDirection: 'keep', minor: true }),
            recommendation({ rule: 'brand_leak', key: 'leak-keep', impactDirection: 'keep' }),
            recommendation({ rule: 'brand_leak', key: 'leak-save' }),
        ]

        it('moves a rule to the minor or keep section only when all its rows are minor or keep, resolved ones included', () => {
            expect(
                sectionRecommendations(groupRecommendations(rows, 'keyword_gap')).map((section) => [
                    section.category,
                    section.groups.map((group) => group.rule),
                ])
            ).toEqual([
                ['waste', ['spend_without_conversions', 'brand_leak']],
                ['fix', ['policy_limited']],
                ['keep', ['brand_overlap']],
                ['minor', ['keyword_gap']],
            ])
        })
    })

    describe('withResolutionOverrides', () => {
        it('applies resolutions made in this session to the matching key only', () => {
            const rows = [
                recommendation({ key: '111' }),
                recommendation({ key: '222', resolution: DISMISSED }),
                recommendation({ key: '333', resolution: DISMISSED }),
                recommendation({ key: '444', resolution: DISMISSED, detectedChange: 'negative_keyword' }),
            ]

            const shown = withResolutionOverrides(rows, {
                '111': { ...DISMISSED, resolution: 'applied' },
                '222': null,
                '444': null,
            })

            expect(unresolved(shown).map((row) => row.key)).toEqual(['222'])
            expect(shown[0].resolution?.resolution).toBe('applied')
        })
    })

    describe('reconcileResolutionOverrides', () => {
        const applied = { ...DISMISSED, resolution: 'applied' as const }

        it.each([
            ['keeps a dismissal an in-flight response does not have yet', DISMISSED, [recommendation({})], true],
            ['keeps a dismissal over an older resolution', DISMISSED, [recommendation({ resolution: applied })], true],
            [
                'keeps a restore an in-flight response does not have yet',
                null,
                [recommendation({ resolution: DISMISSED })],
                true,
            ],
            [
                'drops a dismissal the response agrees with',
                DISMISSED,
                [recommendation({ resolution: DISMISSED })],
                false,
            ],
            ['drops a restore the response agrees with', null, [recommendation({ resolution: null })], false],
            ['drops an override the response has no recommendation for', DISMISSED, [], false],
        ])('%s', (_, override, fromResponse, kept) => {
            const overrides: ResolutionOverrides = { 'key-term': override }

            expect(reconcileResolutionOverrides(overrides, fromResponse)).toEqual(kept ? overrides : {})
        })
    })

    describe('recommendationsShownState', () => {
        const loaded: RecommendationsLoadStatus = {
            sourcesLoading: false,
            responseLoading: false,
            responseError: false,
            connectedSourceCount: 1,
            selectedSourceCount: 1,
            hasRecommendations: true,
        }

        it.each([
            ['first response still loading', { responseLoading: true, hasRecommendations: false }, null],
            ['reload over earlier results', { responseLoading: true }, 'recommendations'],
            ['failed load over earlier results', { responseError: true }, 'error'],
            ['no results', { hasRecommendations: false }, 'empty'],
            ['nothing connected', { connectedSourceCount: 0, selectedSourceCount: 0 }, 'no_connected_source'],
        ] as const)('%s', (_, overrides, expected) => {
            expect(recommendationsShownState({ ...loaded, ...overrides })).toEqual(expected)
        })
    })

    describe('summarizeImpact', () => {
        const campaignRow = (
            rule: MarketingAnalyticsRecommendation['rule'],
            campaign: string,
            impact: number,
            impactDirection: MarketingAnalyticsRecommendation['impactDirection']
        ): MarketingAnalyticsRecommendation =>
            recommendation({ rule, level: 'campaign', subject: campaign, impact, impactDirection })

        it.each([
            {
                name: 'a reviewed campaign counts its savings once',
                rows: [
                    campaignRow('review_campaign', 'Generic', 1000, 'save'),
                    recommendation({ subject: 'waste', campaign: 'Generic', impact: 300 }),
                    campaignRow('brand_leak', 'Generic', 200, 'save'),
                    recommendation({ subject: 'other', campaign: 'Other', impact: 50 }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 1050 }],
            },
            {
                name: 'two budget raises on one campaign count once, and new keywords add up',
                rows: [
                    campaignRow('scale_campaign', 'Generic', 900, 'invest'),
                    campaignRow('budget_constrained', 'Generic', 600, 'invest'),
                    recommendation({
                        rule: 'keyword_gap',
                        subject: 'funnel',
                        campaign: 'Generic',
                        impact: 100,
                        impactDirection: 'invest',
                    }),
                ],
                expected: [{ direction: 'invest', currency: 'USD', amount: 1000 }],
            },
            {
                name: 'search partner savings overlap the search term they bought',
                rows: [
                    campaignRow('search_settings', 'Generic', 400, 'save'),
                    recommendation({ subject: 'partner search', campaign: 'Generic', impact: 400 }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 400 }],
            },
            {
                name: 'the larger network saving covers smaller search term savings',
                rows: [
                    campaignRow('search_settings', 'Generic', 400, 'save'),
                    recommendation({ subject: 'partner search', campaign: 'Generic', impact: 150 }),
                    recommendation({ subject: 'other search', campaign: 'Generic', impact: 100 }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 400 }],
            },
            {
                name: 'search term savings that add up past the network saving count instead',
                rows: [
                    campaignRow('search_settings', 'Generic', 400, 'save'),
                    recommendation({ subject: 'partner search', campaign: 'Generic', impact: 250 }),
                    recommendation({ subject: 'other search', campaign: 'Generic', impact: 250 }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 500 }],
            },
            {
                name: 'brand searches on search partners overlap the network saving',
                rows: [
                    campaignRow('search_settings', 'Generic', 400, 'save'),
                    campaignRow('brand_leak', 'Generic', 400, 'save'),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 400 }],
            },
            {
                name: 'a shared brand leak adds only what exceeds the network savings',
                rows: [
                    campaignRow('search_settings', 'Generic', 400, 'save'),
                    recommendation({
                        rule: 'brand_leak',
                        level: 'account',
                        subject: '2 non-brand campaigns',
                        impact: 500,
                    }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 500 }],
            },
            {
                name: 'a shared brand leak inside the network saving adds nothing',
                rows: [
                    campaignRow('search_settings', 'Generic', 400, 'save'),
                    recommendation({
                        rule: 'brand_leak',
                        level: 'account',
                        subject: '2 non-brand campaigns',
                        impact: 300,
                    }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 400 }],
            },
            {
                name: 'a reviewed campaign covers its network saving once against a shared brand leak',
                rows: [
                    campaignRow('review_campaign', 'Generic', 1000, 'save'),
                    campaignRow('search_settings', 'Generic', 400, 'save'),
                    recommendation({
                        rule: 'brand_leak',
                        level: 'account',
                        subject: '2 non-brand campaigns',
                        impact: 1500,
                    }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 1500 }],
            },
            {
                name: 'a network saving never lowers search term savings plus a shared brand leak',
                rows: [
                    campaignRow('search_settings', 'Generic', 400, 'save'),
                    recommendation({ subject: 'waste', campaign: 'Generic', impact: 500 }),
                    recommendation({
                        rule: 'brand_leak',
                        level: 'account',
                        subject: '2 non-brand campaigns',
                        impact: 300,
                    }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 800 }],
            },
            {
                name: 'reviewing a campaign whose spend is all search term savings keeps a shared brand leak',
                rows: [
                    recommendation({ subject: 'waste', campaign: 'Other', impact: 100 }),
                    campaignRow('review_campaign', 'Other', 100, 'save'),
                    recommendation({
                        rule: 'brand_leak',
                        level: 'account',
                        subject: '2 non-brand campaigns',
                        impact: 200,
                    }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 300 }],
            },
            {
                name: 'one ad account saving does not cover a shared brand leak in another',
                rows: [
                    campaignRow('search_settings', 'Generic', 400, 'save'),
                    recommendation({
                        rule: 'brand_leak',
                        level: 'account',
                        subject: '2 non-brand campaigns',
                        impact: 300,
                        identity: {
                            rule: 'brand_leak',
                            source_type: 'google_ads',
                            customer_id: '222',
                            campaign_id: '',
                            subject: 'acme',
                        },
                    }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 700 }],
            },
            {
                name: 'keep and zero amounts stay out',
                rows: [
                    campaignRow('brand_overlap', 'Brand', 5000, 'keep'),
                    recommendation({ rule: 'striking_distance', subject: 'page', impact: 0, impactDirection: 'gain' }),
                    recommendation({ subject: 'waste', impact: 40 }),
                ],
                expected: [{ direction: 'save', currency: 'USD', amount: 40 }],
            },
        ])('$name', ({ rows, expected }) => {
            expect(summarizeImpact(rows)).toEqual(expected)
        })
    })
})
