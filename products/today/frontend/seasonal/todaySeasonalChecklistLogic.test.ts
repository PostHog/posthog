import { waitFor } from '@testing-library/react'
import { router } from 'kea-router'

import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { initKeaTests } from '~/test/init'

import type { SeasonalChecklistApi } from '../generated/api.schemas'
import { todaySeasonalChecklistLogic } from './todaySeasonalChecklistLogic'

const checklist: SeasonalChecklistApi = {
    campaign: 'test-campaign',
    title: 'Example checklist',
    description: 'Example description.',
    reason: null,
    badge: null,
    bubble: 'Example bubble',
    done_title: 'Done',
    done_description: 'All done.',
    accessories: [],
    snow: false,
    lights: false,
    items: [
        {
            key: 'alerts',
            title: 'Add an alert',
            description: 'Example item.',
            icon: 'bell',
            action: { kind: 'ask_ai', prompt: 'Add an alert to my most viewed insight.' },
            done: null,
            choices: [],
        },
    ],
}

describe('todaySeasonalChecklistLogic', () => {
    beforeEach(() => {
        initKeaTests()
        sessionStorage.clear()
    })

    it('hands an Ask AI item to the AI scene as a one-click request', async () => {
        aiPromptLogic.mount()
        sidePanelStateLogic.mount()
        const logic = todaySeasonalChecklistLogic({ checklist })
        logic.mount()

        logic.actions.itemActionClicked('alerts')

        await waitFor(() =>
            expect(aiPromptLogic.values.pendingPrompts.scene).toMatchObject({
                prompt: 'Add an alert to my most viewed insight.',
                autoSubmit: true,
            })
        )
        expect(removeProjectIdIfPresent(router.values.location.pathname) + router.values.location.search).toBe(
            urls.ai()
        )
        logic.unmount()
    })
})
