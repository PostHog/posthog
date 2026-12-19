import { router } from 'kea-router'

import { MAX_SIDE_PANEL_ID } from '~/layout/ai/aiPanelIds'
import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { AI_PROMPT_HANDOFF_KEY } from '~/layout/ai/aiPromptRequest'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { initKeaTests } from '~/test/init'
import { SidePanelTab } from '~/types'

import { type ComposerSeed, composerSeedLogic } from './composerSeedLogic'

describe('composerSeedLogic', () => {
    beforeEach(() => {
        initKeaTests()
        sessionStorage.clear()
    })

    it.each([
        {
            shown: 'a handed-off seed when the panel closes',
            panelId: MAX_SIDE_PANEL_ID,
            handoffRequestId: 'request-1',
            act: () => sidePanelStateLogic.actions.closeSidePanel(),
            kept: false,
        },
        {
            shown: 'a handed-off seed when the panel switches tabs',
            panelId: MAX_SIDE_PANEL_ID,
            handoffRequestId: 'request-1',
            act: () => sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Notebooks),
            kept: false,
        },
        {
            shown: 'a typed seed when the panel closes',
            panelId: MAX_SIDE_PANEL_ID,
            handoffRequestId: undefined,
            act: () => sidePanelStateLogic.actions.closeSidePanel(),
            kept: true,
        },
        {
            shown: 'a handed-off seed when the page changes',
            panelId: MAX_SIDE_PANEL_ID,
            handoffRequestId: 'request-1',
            act: () => router.actions.push('/insights/other'),
            kept: false,
        },
        {
            shown: 'a handed-off seed when only the hash changes',
            panelId: MAX_SIDE_PANEL_ID,
            handoffRequestId: 'request-1',
            act: () => router.actions.replace(router.values.location.pathname, {}, { panel: 'max:task' }),
            kept: true,
        },
        {
            shown: 'a handed-off scene seed when another task is selected',
            panelId: undefined,
            handoffRequestId: 'request-1',
            act: () => router.actions.push('/insights/first', { task: 'task-1' }),
            kept: false,
        },
        {
            shown: 'a handed-off scene seed when another query changes',
            panelId: undefined,
            handoffRequestId: 'request-1',
            act: () => router.actions.replace('/insights/first', { source: 'today' }),
            kept: true,
        },
        {
            shown: 'a handed-off scene seed when the page changes',
            panelId: undefined,
            handoffRequestId: 'request-1',
            act: () => router.actions.push('/insights/other'),
            kept: false,
        },
        {
            shown: 'a scene seed when the panel closes',
            panelId: undefined,
            handoffRequestId: 'request-1',
            act: () => sidePanelStateLogic.actions.closeSidePanel(),
            kept: true,
        },
    ])('keeps $shown: $kept', ({ panelId, handoffRequestId, act, kept }) => {
        router.actions.push('/insights/first')
        aiPromptLogic.mount()
        sidePanelStateLogic.mount()
        sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Max)
        const logic = composerSeedLogic({ panelId })
        logic.mount()
        const seed: ComposerSeed = { prompt: 'Explain this insight', autoSubmit: true, handoffRequestId }
        sessionStorage.setItem(AI_PROMPT_HANDOFF_KEY, JSON.stringify({ id: 'request-1' }))
        logic.actions.setSeed(seed)

        act()

        expect(logic.values.seed).toEqual(kept ? seed : null)
        expect(sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY) !== null).toBe(kept)
        logic.unmount()
    })
})
