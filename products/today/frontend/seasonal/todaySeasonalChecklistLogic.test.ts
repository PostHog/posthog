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
            choices_title: null,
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

    it('keeps one list of choices open at a time and closes it with the checklist', () => {
        const logic = todaySeasonalChecklistLogic({ checklist })
        logic.mount()

        logic.actions.toggleChoices('alerts')
        logic.actions.toggleChoices('flags')
        const afterSwitch = logic.values.openChoicesKey
        logic.actions.toggleChoices('flags')
        const afterSecondClick = logic.values.openChoicesKey
        logic.actions.toggleChoices('alerts')
        logic.actions.closeChecklist()

        expect([afterSwitch, afterSecondClick, logic.values.openChoicesKey]).toEqual(['flags', null, null])
        logic.unmount()
    })
})
