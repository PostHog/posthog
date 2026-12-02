import { waitFor } from '@testing-library/react'
import { router } from 'kea-router'

import { toast } from '@posthog/quill'

import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { SeasonalChecklistApi } from '../generated/api.schemas'
import { todaySeasonalChecklistLogic } from './todaySeasonalChecklistLogic'

jest.mock('@posthog/quill', () => ({
    ...jest.requireActual('@posthog/quill'),
    toast: Object.assign(jest.fn(), { error: jest.fn() }),
}))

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
    completed_keys: [],
    dismissed: false,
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
        jest.clearAllMocks()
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

    it('starts from the saved progress and saves every change to the server', async () => {
        const saved: unknown[] = []
        useMocks({
            put: {
                '/api/projects/:team_id/today/seasonal_checklist/progress/': async ({ request }) => {
                    saved.push(await request.json())
                    return [200, saved[saved.length - 1]]
                },
            },
        })
        const logic = todaySeasonalChecklistLogic({ checklist: { ...checklist, completed_keys: ['alerts'] } })
        logic.mount()
        const startedDone = logic.values.doneKeys.has('alerts')

        logic.actions.setItemDone('alerts', false, 'checkbox')
        logic.actions.dismissChecklist()

        await waitFor(() => expect(saved).toHaveLength(2))
        expect([startedDone, saved[saved.length - 1]]).toEqual([
            true,
            { campaign: 'test-campaign', completed_keys: [], dismissed: true },
        ])
        logic.unmount()
    })

    it('sends one save at a time and the last one carries every change', async () => {
        const saved: unknown[] = []
        let inFlight = 0
        let mostInFlight = 0
        useMocks({
            put: {
                '/api/projects/:team_id/today/seasonal_checklist/progress/': async ({ request }) => {
                    inFlight += 1
                    mostInFlight = Math.max(mostInFlight, inFlight)
                    const body = await request.json()
                    await new Promise((resolve) => setTimeout(resolve, 20))
                    saved.push(body)
                    inFlight -= 1
                    return [200, body]
                },
            },
        })
        const logic = todaySeasonalChecklistLogic({
            checklist: {
                ...checklist,
                items: [...checklist.items, { ...checklist.items[0], key: 'errors', title: 'Hear about errors' }],
            },
        })
        logic.mount()

        logic.actions.setItemDone('alerts', true, 'checkbox')
        logic.actions.setItemDone('errors', true, 'checkbox')

        await waitFor(() => expect(saved).toHaveLength(2))
        expect([mostInFlight, saved[1]]).toEqual([
            1,
            { campaign: 'test-campaign', completed_keys: ['alerts', 'errors'], dismissed: false },
        ])
        logic.unmount()
    })

    it('puts the progress back when the server does not save it', async () => {
        useMocks({
            put: { '/api/projects/:team_id/today/seasonal_checklist/progress/': () => [500, {}] },
        })
        const logic = todaySeasonalChecklistLogic({ checklist })
        logic.mount()

        logic.actions.setItemDone('alerts', true, 'checkbox')

        await waitFor(() => expect(logic.values.completedKeys).toEqual([]))
        logic.unmount()
    })

    it.each([
        ['shows the checklist again when the save succeeds', 200, false],
        ['keeps the checklist hidden when the save fails', 500, true],
    ])('Undo after the checklist came back %s', async (_name, saveStatus, hidden) => {
        let dismissSaved = false
        let releaseSaves: () => void = () => {}
        const savesReleased = new Promise<void>((resolve) => {
            releaseSaves = resolve
        })
        useMocks({
            put: {
                '/api/projects/:team_id/today/seasonal_checklist/progress/': async ({ request }) => {
                    const body = (await request.json()) as { dismissed: boolean }
                    if (!body.dismissed) {
                        await savesReleased
                        return [saveStatus, body]
                    }
                    dismissSaved = true
                    return [200, body]
                },
            },
        })
        const first = todaySeasonalChecklistLogic({ checklist })
        first.mount()
        first.actions.dismissChecklist()
        await waitFor(() => expect(dismissSaved).toBe(true))
        const undo = (toast as unknown as jest.Mock).mock.calls.at(-1)[0].action.onClick
        first.unmount()

        undo()
        const again = todaySeasonalChecklistLogic({ checklist: { ...checklist, dismissed: true } })
        again.mount()
        const shownWhileSaving = !again.values.dismissed
        releaseSaves()

        if (hidden) {
            await waitFor(() => expect(toast.error).toHaveBeenCalled())
        }
        await waitFor(() => expect(again.values.dismissed).toBe(hidden))
        expect(shownWhileSaving).toBe(true)
        again.unmount()
    })

    it('keeps a pending tick when the checklist mounts again before the save finishes', async () => {
        const saved: unknown[] = []
        let releaseSaves: () => void = () => {}
        const savesReleased = new Promise<void>((resolve) => {
            releaseSaves = resolve
        })
        useMocks({
            put: {
                '/api/projects/:team_id/today/seasonal_checklist/progress/': async ({ request }) => {
                    const body = await request.json()
                    await savesReleased
                    saved.push(body)
                    return [200, body]
                },
            },
        })
        const twoItems = {
            ...checklist,
            items: [...checklist.items, { ...checklist.items[0], key: 'errors', title: 'Hear about errors' }],
        }
        const first = todaySeasonalChecklistLogic({ checklist: twoItems })
        first.mount()
        first.actions.setItemDone('alerts', true, 'checkbox')
        first.unmount()

        const again = todaySeasonalChecklistLogic({ checklist: twoItems })
        again.mount()
        const keptTick = again.values.completedKeys
        releaseSaves()
        again.actions.setItemDone('errors', true, 'checkbox')

        await waitFor(() =>
            expect(saved.at(-1)).toEqual({
                campaign: 'test-campaign',
                completed_keys: ['alerts', 'errors'],
                dismissed: false,
            })
        )
        expect(keptTick).toEqual(['alerts'])
        again.unmount()
    })
})
