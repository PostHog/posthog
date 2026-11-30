import * as retryImportModule from 'lib/utils/retryImport'

import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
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

    it('keeps an investigation whose handoff loads while another run ends', async () => {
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
            logic.actions.startInvestigation()
            toolStreamEventsLogic.actions.emitRunLifecycleEvent({ streamKey: 'another-run', status: 'completed' })
            releaseChunk()
            await new Promise((resolve) => setImmediate(resolve))

            expect(logic.values.investigating).toBe(true)
            expect(aiPromptLogic.values.pendingPrompts.sidepanel?.prompt).toMatch(/^Explain why the insight /)
        } finally {
            loadChunk.mockRestore()
            logic.unmount()
        }
    })
})
