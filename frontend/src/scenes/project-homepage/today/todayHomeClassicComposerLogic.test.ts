import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import * as retryImportModule from 'lib/utils/retryImport'
import { maxContextLogic } from 'scenes/max/maxContextLogic'

import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { AgentMode } from '~/queries/schema/schema-assistant-messages'
import { initKeaTests } from '~/test/init'
import type { EventDefinition } from '~/types'

import { todayHomeClassicComposerLogic } from './todayHomeClassicComposerLogic'

describe('todayHomeClassicComposerLogic', () => {
    beforeEach(() => {
        initKeaTests()
        sessionStorage.clear()
    })

    it('opens a PostHog AI chat that asks the prompt in the picked mode', async () => {
        const logic = todayHomeClassicComposerLogic()
        logic.mount()
        logic.actions.setPrompt('  Why did sign-ups drop?  ')
        logic.actions.setMode(AgentMode.SQL)

        await expectLogic(logic, () => logic.actions.chatStarted(logic.values.prompt)).toFinishAllListeners()

        expect(router.values.location.pathname).toMatch(/\/ai$/)
        expect(router.values.searchParams).toEqual({})
        expect(aiPromptLogic.values.pendingPrompts.scene).toMatchObject({
            prompt: 'Why did sign-ups drop?',
            mode: AgentMode.SQL,
            autoSubmit: true,
        })
        expect(logic.values.prompt).toEqual('')
    })

    it('gives the picked context to the chat before the route change clears it', async () => {
        const logic = todayHomeClassicComposerLogic()
        logic.mount()
        maxContextLogic.actions.addOrUpdateContextEvent({ id: 'event-1', name: '$pageview' } as EventDefinition)

        await expectLogic(logic, () => logic.actions.chatStarted('What happened?')).toFinishAllListeners()

        expect(router.values.searchParams).toEqual({})
        expect(aiPromptLogic.values.pendingPrompts.scene?.uiContext).toMatchObject({
            events: [expect.objectContaining({ name: '$pageview' })],
        })
    })

    it('keeps the draft when the prompt handoff chunk cannot load', async () => {
        const loadChunk = jest
            .spyOn(retryImportModule, 'retryImport')
            .mockRejectedValueOnce(new Error('Chunk unavailable'))
        const logic = todayHomeClassicComposerLogic()
        logic.mount()
        logic.actions.setPrompt('Why did sign-ups drop?')

        try {
            await expectLogic(logic, () => logic.actions.chatStarted(logic.values.prompt)).toFinishAllListeners()

            expect(logic.values.prompt).toBe('Why did sign-ups drop?')
            expect(aiPromptLogic.values.pendingPrompts.scene).toBeNull()
        } finally {
            loadChunk.mockRestore()
            logic.unmount()
        }
    })

    it.each([false, true])(
        'drops the handoff when the composer unmounts while the chunk loads, mounted again %s',
        async (remounted) => {
            const realRetryImport = retryImportModule.retryImport
            let releaseChunk = (): void => {}
            const chunkLoaded = new Promise<void>((resolve) => {
                releaseChunk = resolve
            })
            const loadChunk = jest.spyOn(retryImportModule, 'retryImport').mockImplementationOnce(async (factory) => {
                await chunkLoaded
                return realRetryImport(factory)
            })
            aiPromptLogic.mount()
            sidePanelStateLogic.mount()
            const logic = todayHomeClassicComposerLogic()
            logic.mount()
            const startPath = router.values.location.pathname

            try {
                logic.actions.chatStarted('Why did sign-ups drop?')
                logic.unmount()
                if (remounted) {
                    logic.mount()
                }
                releaseChunk()
                await new Promise((resolve) => setImmediate(resolve))

                expect(aiPromptLogic.values.pendingPrompts.scene).toBeNull()
                expect(router.values.location.pathname).toBe(startPath)
            } finally {
                loadChunk.mockRestore()
            }
        }
    )

    it('keeps a second question in the composer while the first one is still being handed off', async () => {
        const realRetryImport = retryImportModule.retryImport
        let releaseChunk = (): void => {}
        const chunkLoaded = new Promise<void>((resolve) => {
            releaseChunk = resolve
        })
        const loadChunk = jest.spyOn(retryImportModule, 'retryImport').mockImplementationOnce(async (factory) => {
            await chunkLoaded
            return realRetryImport(factory)
        })
        aiPromptLogic.mount()
        sidePanelStateLogic.mount()
        const logic = todayHomeClassicComposerLogic()
        logic.mount()

        try {
            logic.actions.chatStarted('Why did sign-ups drop?')
            expect(logic.values.launching).toBe(true)
            logic.actions.setPrompt('Which pages lost traffic?')
            logic.actions.chatStarted('Which pages lost traffic?')
            expect(logic.values.prompt).toBe('Which pages lost traffic?')
            releaseChunk()
            await expectLogic(logic).toFinishAllListeners()

            expect(aiPromptLogic.values.pendingPrompts.scene?.prompt).toBe('Why did sign-ups drop?')
            expect(logic.values).toMatchObject({ launching: false, prompt: 'Which pages lost traffic?' })
        } finally {
            loadChunk.mockRestore()
            logic.unmount()
        }
    })
})
