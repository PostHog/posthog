import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { maxMocks } from 'scenes/max/testUtils'
import { urls } from 'scenes/urls'

import { MAX_SIDE_PANEL_ID } from '~/layout/ai/aiPanelIds'
import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { AI_PROMPT_HANDOFF_KEY } from '~/layout/ai/aiPromptRequest'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { SidePanelTab } from '~/types'

import { composerSeedLogic } from 'products/posthog_ai/frontend/api/logics'

import { missingLinkInvestigateLogic } from './missingLinkInvestigateLogic'
import { MissingLinkEventContext } from './missingLinkTelemetry'

const eventContext: MissingLinkEventContext = { missing: ['trace'], source: 'log-drawer', service_name: 'checkout-api' }

describe('missingLinkInvestigateLogic', () => {
    let logic: ReturnType<typeof missingLinkInvestigateLogic.build>

    beforeEach(() => {
        useMocks(maxMocks)
        initKeaTests()
        sidePanelStateLogic.mount()
        sidePanelStateLogic.actions.setSidePanelAvailable(true)
        composerSeedLogic({ panelId: MAX_SIDE_PANEL_ID }).mount()
        logic = missingLinkInvestigateLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        composerSeedLogic({ panelId: MAX_SIDE_PANEL_ID }).unmount()
    })

    test.each([
        { name: 'new view, no rail', flags: [FEATURE_FLAGS.PHAI_SANDBOX_MODE], route: 'side-panel-task' },
        { name: 'legacy view, no rail', flags: [], route: 'legacy-ask' },
        {
            name: 'new view, rail',
            flags: [FEATURE_FLAGS.PHAI_SANDBOX_MODE, FEATURE_FLAGS.TODAY_RAIL_NAV],
            route: 'side-panel-task',
        },
        { name: 'legacy view, rail', flags: [FEATURE_FLAGS.TODAY_RAIL_NAV], route: 'ai-scene' },
    ])('$name sends the prompt to PostHog AI', async ({ flags, route }) => {
        featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
        router.actions.push('/logs')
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
        const capture = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)

        await expectLogic(logic, () => {
            logic.actions.startTask('Find the missing session ID', () => {}, eventContext)
        }).toFinishAllListeners()

        const seed = composerSeedLogic({ panelId: MAX_SIDE_PANEL_ID }).values.seed
        expect(capture.mock.calls.filter(([event]) => event.startsWith('logs missing link'))).toEqual([
            ['logs missing link investigate clicked', { ...eventContext, option: 'posthog-ai-task', route }],
        ])
        capture.mockRestore()
        const handedOffPopup = {
            opener: null,
            href: expect.stringMatching(/\/ai$/),
            handoff: expect.objectContaining({ prompt: 'Find the missing session ID', autoSubmit: true }),
        }
        expect({
            seeded: seed?.prompt ?? null,
            sidePanelTab: sidePanelStateLogic.values.sidePanelOpen ? sidePanelStateLogic.values.selectedTab : null,
            newTab: openedTabs,
            prompt: aiPromptLogic.values.pendingPrompts.scene?.prompt ?? null,
            path: removeProjectIdIfPresent(router.values.location.pathname) + router.values.location.search,
            popup: {
                opener: popup.opener,
                href: popup.location.href,
                handoff: JSON.parse(popupStorage.get(AI_PROMPT_HANDOFF_KEY) ?? 'null'),
            },
        }).toEqual({
            seeded: route === 'side-panel-task' ? 'Find the missing session ID' : null,
            sidePanelTab: route === 'side-panel-task' ? SidePanelTab.Max : null,
            newTab: route === 'legacy-ask' ? 1 : 0,
            prompt: route === 'ai-scene' ? 'Find the missing session ID' : null,
            path: route === 'ai-scene' ? urls.ai() : '/logs',
            popup: route === 'legacy-ask' ? handedOffPopup : { opener: window, href: '', handoff: null },
        })
        open.mockRestore()
    })
})
