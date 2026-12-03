import { MOCK_DEFAULT_ORGANIZATION } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { maxMocks } from 'scenes/max/testUtils'
import { organizationLogic } from 'scenes/organizationLogic'
import { urls } from 'scenes/urls'

import { MAX_SIDE_PANEL_ID } from '~/layout/ai/aiPanelIds'
import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { AI_PROMPT_HANDOFF_KEY } from '~/layout/ai/aiPromptRequest'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { InsightShortId, SidePanelTab } from '~/types'

import { composerSeedLogic } from 'products/posthog_ai/frontend/api/logics'
import type { AnomalySeriesApi } from 'products/signals/frontend/generated/api.schemas'

import { anomalyInvestigateLogic } from './anomalyInvestigateLogic'
import {
    ANOMALY_INVESTIGATE_PROMPT,
    anomalyInvestigateContextItems,
    anomalyInvestigateMessage,
} from './anomalyInvestigatePrompt'

function makeSeries(
    shortId: string,
    insightUrl = `http://localhost/project/997/insights/${shortId}`
): AnomalySeriesApi {
    return {
        insight_id: 7,
        insight_name: 'Signups',
        insight_url: insightUrl,
        series_key: `series-${shortId}`,
        series_label: 'Pageviews',
        breakdown_value: null,
        interval: 'day',
        scored_buckets: 14,
        flagged_buckets: 1,
        anomaly_rate: 1 / 14,
        expected_buckets: 14,
        coverage: 1,
        scored_through: '2026-11-16T00:00:00+00:00',
        first_flagged_bucket: '2026-11-15T00:00:00+00:00',
        last_flagged_bucket: '2026-11-15T00:00:00+00:00',
        flagged_points: [
            {
                bucket_start: '2026-11-15T00:00:00+00:00',
                value: 3,
                score: 9.1,
                anomaly_kind: 'drop',
                anomaly_reason: 'Far below usual.',
            },
        ],
        dashboards: [],
    }
}

const SERIES = makeSeries('abc123')
const CONTEXT_ITEMS = anomalyInvestigateContextItems(SERIES, 'abc123' as InsightShortId)
const MESSAGE = anomalyInvestigateMessage(CONTEXT_ITEMS)

describe('anomalyInvestigateLogic', () => {
    let logic: ReturnType<typeof anomalyInvestigateLogic.build>
    let capture: jest.SpyInstance

    beforeEach(() => {
        useMocks(maxMocks)
        initKeaTests()
        sidePanelStateLogic.mount()
        sidePanelStateLogic.actions.setSidePanelAvailable(true)
        composerSeedLogic({ panelId: MAX_SIDE_PANEL_ID }).mount()
        logic = anomalyInvestigateLogic()
        logic.mount()
        router.actions.push('/insights')
        capture = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)
    })

    afterEach(() => {
        capture.mockRestore()
        logic.unmount()
        composerSeedLogic({ panelId: MAX_SIDE_PANEL_ID }).unmount()
    })

    function setFlags(flags: string[]): void {
        featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
    }

    function investigateCaptures(): unknown[] {
        return capture.mock.calls.filter(([event]) => event === 'anomalies tab investigate clicked')
    }

    test.each([
        { name: 'new view, no rail', flags: [FEATURE_FLAGS.PHAI_SANDBOX_MODE], route: 'side-panel-task' },
        { name: 'legacy view, no rail', flags: [], route: 'legacy-ask' },
        {
            name: 'new view, rail',
            flags: [FEATURE_FLAGS.PHAI_SANDBOX_MODE, FEATURE_FLAGS.TODAY_RAIL_NAV],
            route: 'side-panel-task',
        },
        { name: 'legacy view, rail', flags: [FEATURE_FLAGS.TODAY_RAIL_NAV], route: 'ai-scene' },
    ])('$name sends the investigation to PostHog AI', async ({ flags, route }) => {
        setFlags(flags)
        const popupStorage = new Map<string, string>()
        const popup = {
            opener: window,
            location: { href: '' },
            sessionStorage: { setItem: (key: string, value: string) => popupStorage.set(key, value) },
        }
        let openedTabs = 0
        const open = jest.spyOn(window, 'open').mockImplementation(() => {
            openedTabs += 1
            return popup as unknown as Window
        })

        await expectLogic(logic, () => {
            logic.actions.startInvestigation(SERIES)
        }).toFinishAllListeners()
        open.mockRestore()

        const seed = composerSeedLogic({ panelId: MAX_SIDE_PANEL_ID }).values.seed
        expect(investigateCaptures()).toEqual([['anomalies tab investigate clicked', { interval: 'day', route }]])
        expect({
            seed: seed ? { prompt: seed.prompt, contextItems: seed.contextItems } : null,
            sidePanelTab: sidePanelStateLogic.values.sidePanelOpen ? sidePanelStateLogic.values.selectedTab : null,
            newTab: openedTabs,
            newTabHandoff: JSON.parse(popupStorage.get(AI_PROMPT_HANDOFF_KEY) ?? 'null')?.prompt ?? null,
            scenePrompt: aiPromptLogic.values.pendingPrompts.scene?.prompt ?? null,
            path: removeProjectIdIfPresent(router.values.location.pathname) + router.values.location.search,
        }).toEqual({
            seed:
                route === 'side-panel-task'
                    ? { prompt: ANOMALY_INVESTIGATE_PROMPT, contextItems: CONTEXT_ITEMS }
                    : null,
            sidePanelTab: route === 'side-panel-task' ? SidePanelTab.Max : null,
            newTab: route === 'legacy-ask' ? 1 : 0,
            newTabHandoff: route === 'legacy-ask' ? MESSAGE : null,
            scenePrompt: route === 'ai-scene' ? MESSAGE : null,
            path: route === 'ai-scene' ? urls.ai() : '/insights',
        })
    })

    test.each([
        { approved: true, autoSubmit: true },
        { approved: false, autoSubmit: false },
    ])('submits the seed only with AI consent ($approved)', async ({ approved, autoSubmit }) => {
        setFlags([FEATURE_FLAGS.PHAI_SANDBOX_MODE])
        organizationLogic.actions.loadCurrentOrganizationSuccess({
            ...MOCK_DEFAULT_ORGANIZATION,
            is_ai_data_processing_approved: approved,
        })

        await expectLogic(logic, () => {
            logic.actions.startInvestigation(SERIES)
        }).toFinishAllListeners()

        expect(composerSeedLogic({ panelId: MAX_SIDE_PANEL_ID }).values.seed?.autoSubmit).toBe(autoSubmit)
    })

    test('a second click while the first investigation starts does not queue another', async () => {
        setFlags([FEATURE_FLAGS.PHAI_SANDBOX_MODE])
        organizationLogic.actions.loadCurrentOrganizationSuccess({
            ...MOCK_DEFAULT_ORGANIZATION,
            is_ai_data_processing_approved: true,
        })

        await expectLogic(logic, () => {
            logic.actions.startInvestigation(SERIES)
            logic.actions.startInvestigation(makeSeries('other456'))
        }).toFinishAllListeners()

        expect(investigateCaptures().map(([, properties]: any) => properties.route)).toEqual([
            'side-panel-task',
            'side-panel-already-launching',
        ])
        expect(composerSeedLogic({ panelId: MAX_SIDE_PANEL_ID }).values.seed?.contextItems).toEqual(CONTEXT_ITEMS)
        expect(logic.values.launchedSeriesKey).toBe('7-series-abc123-day')
    })

    test('does nothing for a row whose link names no insight', async () => {
        setFlags([FEATURE_FLAGS.PHAI_SANDBOX_MODE])

        await expectLogic(logic, () => {
            logic.actions.startInvestigation(makeSeries('abc123', 'http://localhost/project/997/dashboard/1'))
        }).toFinishAllListeners()

        expect(investigateCaptures()).toEqual([])
        expect(composerSeedLogic({ panelId: MAX_SIDE_PANEL_ID }).values.seed).toBeNull()
        expect(sidePanelStateLogic.values.sidePanelOpen).toBe(false)
    })
})
