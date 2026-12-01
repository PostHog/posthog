import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'
import {
    MarketingAnalyticsTab,
    SetupSection,
    marketingAnalyticsLogic,
} from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsLogic'
import { marketingAnalyticsSettingsLogic } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsSettingsLogic'
import { MARKETING_ANALYTICS_DATA_COLLECTION_NODE_ID } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsTilesLogic'

import { useMocks } from '~/mocks/jest'
import { dataNodeCollectionLogic } from '~/queries/nodes/DataNode/dataNodeCollectionLogic'
import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { ConversionGoalFilter, MarketingAnalyticsRecommendation, NodeKind } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import { TeamType } from '~/types'

import { recommendationsLogic } from './recommendationsLogic'

const RESOLUTIONS_URL = '/api/projects/:team_id/marketing_analytics_recommendation_resolutions/'
const QUERY_URL = '/api/environments/:team_id/query/MarketingAnalyticsRecommendationsQuery/'
const DISMISSED = { id: 'resolution-1', resolution: 'dismissed' as const, resolved_at: '2026-11-01T00:00:00Z' }

const RECOMMENDATION: MarketingAnalyticsRecommendation = {
    rule: 'spend_without_conversions',
    level: 'search_term',
    subject: 'example shoes',
    campaign: 'Search',
    identity: {
        rule: 'spend_without_conversions',
        source_type: 'google_ads',
        customer_id: '1234567890',
        campaign_id: '',
        subject: 'example shoes',
    },
    key: 'key-example-shoes',
    action: 'Add it as a negative keyword',
    reason: 'No conversions',
    impact: 100,
    impactDirection: 'save',
    impactType: 'measured',
    currency: 'USD',
}

describe('recommendationsLogic', () => {
    let logic: ReturnType<typeof recommendationsLogic.build>

    beforeEach(() => {
        useMocks({
            get: { '/api/environments/:team_id/external_data_sources/': { results: [] } },
            post: { [QUERY_URL]: { results: [RECOMMENDATION], disclaimer: '' } },
        })
        initKeaTests()
        logic = recommendationsLogic()
        logic.mount()
        // The section hands its query to the node the same way.
        dataNodeLogic(logic.values.dataNodeProps)
    })

    const respond = (results: MarketingAnalyticsRecommendation[]): void => {
        dataNodeLogic(logic.values.dataNodeProps).actions.loadDataSuccess({ results, disclaimer: '' })
    }

    it.each([
        {
            name: 'opening reports the entry point',
            run: () => logic.actions.openRecommendations('brand_leak', 'intro', 7),
            reported: () => marketingAnalyticsLogic.actionCreators.reportRecommendationsOpened('intro', 7),
        },
        {
            name: 'selecting a rule reports the rule',
            run: () => logic.actions.selectRule('keyword_gap', 3),
            reported: () => marketingAnalyticsLogic.actionCreators.reportRecommendationsRuleSelected('keyword_gap', 3),
        },
        {
            name: 'closing reports the rule that was open',
            run: () => {
                logic.actions.openRecommendations('brand_leak', 'button', 7)
                logic.actions.closeRecommendations()
            },
            reported: () => marketingAnalyticsLogic.actionCreators.reportRecommendationsClosed('brand_leak'),
        },
        {
            name: 'dismissing the intro reports it',
            run: () => logic.actions.dismissIntro(),
            reported: () => marketingAnalyticsLogic.actionCreators.reportRecommendationsIntroDismissed(),
        },
    ])('$name', async ({ run, reported }) => {
        await expectLogic(marketingAnalyticsLogic, run).toDispatchActions([reported()])
    })

    it.each([
        { picked: ['purchases'], source: 'posthog' as const, marked: [false, true] },
        { picked: [], source: 'google_ads' as const, marked: [false, false] },
    ])(
        'judges by $source with goals $picked and runs again once the team saves them',
        async ({ picked, source, marked }) => {
            useMocks({
                patch: {
                    '/api/environments/:team_id': async ({ request }) => [
                        200,
                        { ...teamLogic.values.currentTeam, ...((await request.json()) as Partial<TeamType>) },
                    ],
                },
            })
            const goal = (id: string, marked: boolean): ConversionGoalFilter => ({
                kind: NodeKind.EventsNode,
                event: id,
                conversion_goal_id: id,
                conversion_goal_name: id,
                schema_map: {},
                use_in_recommendations: marked,
            })
            const settings = marketingAnalyticsSettingsLogic()
            settings.mount()
            await expectLogic(settings, () =>
                settings.actions.updateConversionGoals([goal('signups', true), goal('purchases', false)])
            ).toFinishAllListeners()
            const node = dataNodeLogic(logic.values.dataNodeProps)
            node.mount()

            await expectLogic(logic, () => logic.actions.setConversionSource(picked))
                .toDispatchActions([
                    teamLogic.actionTypes.updateCurrentTeamSuccess,
                    node.actionTypes.loadData,
                    marketingAnalyticsLogic.actionCreators.reportRecommendationsConversionSourceChanged(
                        source,
                        picked.length
                    ),
                ])
                .toMatchValues({ conversionSourceSaving: false })
            expect(settings.values.conversion_goals.map((g) => g.use_in_recommendations)).toEqual(marked)
        }
    )

    it('reloads with the dashboard and leaves its reload button idle while loading', async () => {
        const dashboardNodes = dataNodeCollectionLogic({ key: MARKETING_ANALYTICS_DATA_COLLECTION_NODE_ID })
        dashboardNodes.mount()
        const node = dataNodeLogic(logic.values.dataNodeProps)
        node.mount()

        await expectLogic(node, () => dashboardNodes.actions.reloadAll()).toDispatchActions([
            (action) => action.type === node.actionTypes.loadData && action.payload.refresh === 'force_async',
        ])

        expect(logic.values.responseLoading).toBe(true)
        expect(dashboardNodes.values.areAnyLoading).toBe(false)
    })

    it.each(['dismissed', 'applied'] as const)(
        'hides a recommendation marked %s, reloads, and undoes it from the toast',
        async (resolution) => {
            let posted: Record<string, unknown> | undefined
            useMocks({
                post: {
                    [RESOLUTIONS_URL]: async ({ request }) => {
                        posted = (await request.json()) as Record<string, unknown>
                        return [
                            201,
                            {
                                id: 'resolution-1',
                                ...posted,
                                key: RECOMMENDATION.key,
                                resolved_by: null,
                                resolved_at: '2026-11-01T00:00:00Z',
                                created_at: '2026-11-01T00:00:00Z',
                            },
                        ]
                    },
                },
                delete: { [`${RESOLUTIONS_URL}:id/`]: [204] },
            })
            const toast = jest.spyOn(lemonToast, 'success')
            logic.actions.setShowResolved(true)

            await expectLogic(marketingAnalyticsLogic, () =>
                logic.actions.resolveRecommendation(RECOMMENDATION, resolution)
            ).toDispatchActions([
                marketingAnalyticsLogic.actionCreators.reportRecommendationResolved(
                    'spend_without_conversions',
                    'search_term',
                    resolution
                ),
            ])
            await expectLogic(logic).toDispatchActions(['loadData'])
            expect(posted).toEqual({ identity: RECOMMENDATION.identity, resolution })
            expect(logic.values.resolutionOverrides[RECOMMENDATION.key]?.resolution).toBe(resolution)
            expect(logic.values.pendingKeys).toEqual([])

            await expectLogic(marketingAnalyticsLogic, () =>
                toast.mock.calls[0][1]?.button?.action()
            ).toDispatchActions([
                marketingAnalyticsLogic.actionCreators.reportRecommendationsActionClicked(
                    'undo',
                    'toast',
                    'spend_without_conversions'
                ),
                marketingAnalyticsLogic.actionCreators.reportRecommendationRestored(
                    'spend_without_conversions',
                    'search_term',
                    resolution
                ),
            ])
            expect(logic.values.resolutionOverrides[RECOMMENDATION.key]).toBeNull()
            expect(logic.values.pendingKeys).toEqual([])
            // The toggle hides with nothing resolved, so the next dismiss must not leave its row on screen.
            expect(logic.values.showResolved).toBe(false)
        }
    )

    it.each([
        {
            action: 'edit_conversion_goals' as const,
            setup: true,
            tab: MarketingAnalyticsTab.SETUP,
            section: SetupSection.CONVERSION_GOALS,
        },
        {
            action: 'open_utm_audit' as const,
            setup: true,
            tab: MarketingAnalyticsTab.SETUP,
            section: SetupSection.INTEGRATION_HEALTH,
        },
        {
            action: 'open_utm_audit' as const,
            setup: false,
            tab: MarketingAnalyticsTab.INTEGRATION_HEALTH,
            section: undefined,
        },
    ])('$action with Setup $setup leaves the modal for $tab', ({ action, setup, tab, section }) => {
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.MARKETING_ANALYTICS_SETUP]: setup,
            [FEATURE_FLAGS.MARKETING_ANALYTICS_UTM_AUDIT]: true,
        })
        logic.actions.openRecommendations('review_campaign', 'button', 1)
        logic.actions.openDataGapTarget(action, 'modal_data_gaps')

        expect(logic.values.selectedRule).toBeNull()
        expect(marketingAnalyticsLogic.values.activeTab).toEqual(tab)
        if (section) {
            expect(marketingAnalyticsLogic.values.setupSection).toEqual(section)
        }
    })

    it('keeps a dismissal hidden when a response that started before it arrives', async () => {
        await expectLogic(logic)
            .toDispatchActions(['loadDataSuccess'])
            .toMatchValues({ activeRecommendations: [RECOMMENDATION] })
        respond([RECOMMENDATION])
        logic.actions.resolutionSaved(RECOMMENDATION.key, DISMISSED)

        await expectLogic(logic, () => respond([RECOMMENDATION])).toMatchValues({ activeRecommendations: [] })
        expect(logic.values.resolutionOverrides).toEqual({ [RECOMMENDATION.key]: DISMISSED })

        await expectLogic(logic, () => respond([{ ...RECOMMENDATION, resolution: DISMISSED }])).toMatchValues({
            activeRecommendations: [],
            resolutionOverrides: {},
        })
    })

    it('keeps the open rule in view, with no rows, after its last recommendation is resolved', async () => {
        const other = { ...RECOMMENDATION, rule: 'keyword_gap' as const, key: 'key-other' }
        respond([RECOMMENDATION, other])
        logic.actions.openRecommendations('spend_without_conversions', 'button', 2)
        logic.actions.resolutionSaved(RECOMMENDATION.key, DISMISSED)

        expect(logic.values.selectedGroup).toMatchObject({
            rule: 'spend_without_conversions',
            recommendations: [],
        })

        logic.actions.setShowResolved(true)
        expect(logic.values).toMatchObject({
            showingResolved: true,
            resolvedRecommendations: [{ key: RECOMMENDATION.key }],
        })

        await expectLogic(marketingAnalyticsLogic, () => logic.actions.selectRule('keyword_gap', 1)).toDispatchActions([
            marketingAnalyticsLogic.actionCreators.reportRecommendationsRuleSelected('keyword_gap', 1),
        ])
        expect(logic.values.groups.map((group) => group.rule)).toEqual(['keyword_gap'])
        expect(logic.values.showingResolved).toBe(false)
    })

    it.each([
        { status: 500, body: { detail: 'nope' }, toast: "Couldn't dismiss the recommendation. Try again." },
        {
            status: 403,
            body: { type: 'authentication_error', code: 'permission_denied', detail: 'No access to the sources.' },
            toast: 'No access to the sources.',
        },
    ])(
        'clears the pending state and reports nothing when resolving fails with $status',
        async ({ status, body, toast }) => {
            useMocks({ post: { [RESOLUTIONS_URL]: () => [status, body] } })
            const error = jest.spyOn(lemonToast, 'error')

            await expectLogic(logic, () => logic.actions.resolveRecommendation(RECOMMENDATION, 'dismissed'))
                .toDispatchActions(['resolutionRequestFailed'])
                .toNotHaveDispatchedActions(['resolutionSaved'])
            expect(logic.values.resolutionOverrides).toEqual({})
            expect(logic.values.pendingKeys).toEqual([])
            expect(error).toHaveBeenLastCalledWith(toast)
        }
    )

    it('drops the local resolution when someone else already restored it', async () => {
        useMocks({ delete: { [`${RESOLUTIONS_URL}:id/`]: () => [404, { detail: 'Not found.' }] } })
        const resolved = { ...RECOMMENDATION, resolution: DISMISSED }

        await expectLogic(logic, () => logic.actions.restoreRecommendation(resolved))
            .toDispatchActions(['resolutionRemoved'])
            .toNotHaveDispatchedActions(['resolutionRequestFailed'])
        expect(logic.values.resolutionOverrides[RECOMMENDATION.key]).toBeNull()
        expect(logic.values.pendingKeys).toEqual([])
    })
})
