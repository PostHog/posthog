import * as retryImportModule from 'lib/utils/retryImport'

import { MAX_SIDE_PANEL_ID } from '~/layout/ai/aiPanelIds'
import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { runnerPanelLogic } from '~/layout/ai/runnerPanelLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { InsightShortId } from '~/types'

import { toolStreamEventsLogic } from 'products/posthog_ai/frontend/api/logics'

import { explainChartLogic } from './explainChartLogic'

describe('explainChartLogic', () => {
    beforeEach(() => {
        useMocks({
            get: {
                '/api/environments/:team_id/insights/': { results: [{}] },
            },
        })
        initKeaTests()
        sessionStorage.clear()
    })

    it('keeps an investigation whose handoff loads while another run starts and ends', async () => {
        aiPromptLogic.mount()
        sidePanelStateLogic.mount()
        toolStreamEventsLogic.mount()
        const logic = explainChartLogic({ dashboardItemId: '123' as InsightShortId })
        logic.mount()
        const realRetryImport = retryImportModule.retryImport
        let releaseChunk = (): void => {}
        const chunkLoaded = new Promise<void>((resolve) => {
            releaseChunk = resolve
        })
        const loadChunk = jest.spyOn(retryImportModule, 'retryImport').mockImplementationOnce(async (factory) => {
            await chunkLoaded
            return realRetryImport(factory)
        })

        try {
            const panel = runnerPanelLogic({ panelId: MAX_SIDE_PANEL_ID })
            logic.actions.startInvestigation()
            panel.actions.setActiveCreation({ streamKey: 'another-run' })
            toolStreamEventsLogic.actions.emitRunLifecycleEvent({ streamKey: 'another-run', status: 'completed' })
            releaseChunk()
            await new Promise((resolve) => setImmediate(resolve))
            const handoff = aiPromptLogic.values.pendingPrompts.sidepanel
            panel.actions.setActiveCreation({ streamKey: 'handoff-run', handoffRequestId: handoff?.id })

            expect(logic.values.investigating).toBe(true)
            expect(handoff?.prompt).toMatch(/^Explain why the insight /)
            expect(logic.values.investigationStreamKey).toBe('handoff-run')
        } finally {
            loadChunk.mockRestore()
            logic.unmount()
        }
    })
})
