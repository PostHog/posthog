import { router } from 'kea-router'

import { getCurrentTeamId, getCurrentUserIdOrNone } from 'lib/utils/getAppContext'
import { openAiPrompt } from 'lib/utils/openAiPrompt'
import * as retryImportModule from 'lib/utils/retryImport'
import { openInAppAiPrompt } from 'scenes/max/openInAppAiPrompt'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { initKeaTests } from '~/test/init'
import { SidePanelTab } from '~/types'

import { aiPromptLogic } from './aiPromptLogic'
import { AI_PROMPT_HANDOFF_KEY, AiPromptRequest } from './aiPromptRequest'

describe('aiPromptLogic', () => {
    beforeEach(() => {
        initKeaTests()
        sessionStorage.clear()
    })

    const request = (): AiPromptRequest => ({
        id: 'request-1',
        createdAt: Date.now(),
        projectId: getCurrentTeamId(),
        userId: getCurrentUserIdOrNone(),
        prompt: 'Explain the demo chart',
        autoSubmit: true,
    })

    it.each(['scene', 'sidepanel'] as const)('consumes only the matching request for %s', (target) => {
        const logic = aiPromptLogic()
        logic.mount()
        const pending = request()
        logic.actions.requestPrompt(target, pending)
        logic.actions.consumePrompt(target, 'older-request')
        expect(logic.values.pendingPrompts[target]).toEqual(pending)
        logic.actions.consumePrompt(target, pending.id)
        expect(logic.values.pendingPrompts[target]).toBeNull()
        logic.unmount()
    })

    it.each(['valid', 'expired', 'other-project', 'other-user', 'malformed'] as const)(
        'keeps a %s new-tab handoff until the composer consumes it',
        (kind) => {
            const pending = request()
            if (kind === 'expired') {
                pending.createdAt -= 60001
            }
            if (kind === 'other-project') {
                pending.projectId += 1
            }
            if (kind === 'other-user') {
                pending.userId = 'another-user'
            }
            sessionStorage.setItem(AI_PROMPT_HANDOFF_KEY, kind === 'malformed' ? '{' : JSON.stringify(pending))
            const logic = aiPromptLogic()
            logic.mount()
            expect(logic.values.pendingPrompts.scene).toEqual(kind === 'valid' ? pending : null)
            expect(sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY)).toEqual(
                kind === 'valid' ? JSON.stringify(pending) : null
            )
            logic.unmount()
            const reopened = aiPromptLogic()
            reopened.mount()
            expect(reopened.values.pendingPrompts.scene).toEqual(kind === 'valid' ? pending : null)
            reopened.actions.consumePrompt('scene', pending.id)
            expect(sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY)).toEqual(
                kind === 'valid' ? JSON.stringify(pending) : null
            )
            reopened.actions.acknowledgePrompt('older-request')
            expect(sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY)).toEqual(
                kind === 'valid' ? JSON.stringify(pending) : null
            )
            reopened.actions.acknowledgePrompt(pending.id)
            expect(sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY)).toBeNull()
            reopened.unmount()
        }
    )

    it.each(['scene', 'new-tab', 'sidepanel'] as const)(
        'keeps a %s handoff recoverable at its destination',
        (target) => {
            const logic = aiPromptLogic()
            logic.mount()
            sidePanelStateLogic.mount()
            let closed = false
            const popup = {
                sessionStorage: {
                    setItem: () => {
                        throw new DOMException('Storage unavailable', 'QuotaExceededError')
                    },
                },
                close: () => {
                    closed = true
                },
            } as unknown as Window

            openInAppAiPrompt('Explain the demo chart', { target }, popup)

            const destination = target === 'sidepanel' ? 'sidepanel' : 'scene'
            expect(logic.values.pendingPrompts[destination]).toMatchObject({
                prompt: 'Explain the demo chart',
                autoSubmit: true,
            })
            expect(closed).toBe(target === 'new-tab')
            logic.unmount()
            logic.mount()
            expect(logic.values.pendingPrompts[destination]).toMatchObject({ prompt: 'Explain the demo chart' })
            sidePanelStateLogic.unmount()
            logic.unmount()
        }
    )

    it.each([
        { shown: 'both from one caller', firstCancelled: false, results: [true, true], tabs: 1 },
        { shown: 'the first from a caller that went away', firstCancelled: true, results: [false, true], tabs: 2 },
    ])('opens a repeated prompt once when $shown', async ({ firstCancelled, results, tabs }) => {
        const realRetryImport = retryImportModule.retryImport
        let releaseChunk = (): void => {}
        const chunkLoaded = new Promise<void>((resolve) => {
            releaseChunk = resolve
        })
        const loadChunk = jest.spyOn(retryImportModule, 'retryImport').mockImplementation(async (factory) => {
            await chunkLoaded
            return realRetryImport(factory)
        })
        let openedTabs = 0
        const popupStorage = new Map<string, string>()
        const popup = {
            opener: window,
            location: { href: '' },
            sessionStorage: { setItem: (key: string, value: string) => popupStorage.set(key, value) },
            close: () => {},
        }
        const open = jest.spyOn(window, 'open').mockImplementation(() => {
            openedTabs += 1
            return popup as unknown as Window
        })

        try {
            const first = openAiPrompt('Explain the demo chart', {
                target: 'new-tab',
                isCancelled: () => firstCancelled,
            })
            const second = openAiPrompt('Explain the demo chart', { target: 'new-tab' })
            releaseChunk()

            expect(await Promise.all([first, second])).toEqual(results)
            expect(openedTabs).toBe(tabs)
            expect(JSON.parse(popupStorage.get(AI_PROMPT_HANDOFF_KEY) ?? 'null')).toMatchObject({
                prompt: 'Explain the demo chart',
            })
            expect(await openAiPrompt('Explain the demo chart', { target: 'new-tab' })).toBe(true)
            expect(openedTabs).toBe(tabs + 1)
        } finally {
            loadChunk.mockRestore()
            open.mockRestore()
        }
    })

    it.each([
        { shown: 'closes the panel', act: () => sidePanelStateLogic.actions.closeSidePanel(), kept: false },
        {
            shown: 'switches to another panel tab',
            act: () => sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Notebooks),
            kept: false,
        },
        {
            shown: 'opens PostHog AI again',
            act: () => sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Max),
            kept: true,
        },
        { shown: 'goes to another page', act: () => router.actions.push('/insights/second'), kept: false },
        {
            shown: 'changes only the query',
            act: () => router.actions.replace('/insights/first', { step: 'useful' }, router.values.hashParams),
            kept: true,
        },
    ])('clears a queued side panel request when the person $shown', ({ act, kept }) => {
        router.actions.push('/insights/first')
        const logic = aiPromptLogic()
        logic.mount()
        sidePanelStateLogic.mount()
        sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Max)
        const pending = { ...request(), target: 'sidepanel' as const }
        sessionStorage.setItem(AI_PROMPT_HANDOFF_KEY, JSON.stringify(pending))
        logic.actions.requestPrompt('sidepanel', pending)

        act()

        expect(logic.values.pendingPrompts.sidepanel).toEqual(kept ? pending : null)
        expect(sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY)).toEqual(kept ? JSON.stringify(pending) : null)
        sidePanelStateLogic.unmount()
        logic.unmount()
    })

    it.each([
        { shown: 'leaves the AI scene', path: '/insights', search: {}, kept: false },
        { shown: 'opens a task on the AI scene', path: '/ai', search: { task: 'task-1' }, kept: false },
        { shown: 'stays on the AI scene', path: '/ai', search: { chat: 'new' }, kept: true },
    ])('clears a queued scene request when the person $shown', ({ path, search, kept }) => {
        router.actions.push('/ai')
        const logic = aiPromptLogic()
        logic.mount()
        const pending = request()
        sessionStorage.setItem(AI_PROMPT_HANDOFF_KEY, JSON.stringify(pending))
        logic.actions.requestPrompt('scene', pending)

        router.actions.push(path, search)

        expect(logic.values.pendingPrompts.scene).toEqual(kept ? pending : null)
        expect(sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY)).toEqual(kept ? JSON.stringify(pending) : null)
        logic.unmount()
    })

    it.each([
        { shown: 'the page changes', go: () => router.actions.push('/insights/second'), opened: false },
        {
            shown: 'the page changes and comes back',
            go: () => {
                router.actions.push('/insights/second')
                router.actions.push('/insights/first')
            },
            opened: false,
        },
        {
            shown: 'only the search changes',
            go: () => router.actions.replace('/insights/first', { step: 'useful' }),
            opened: true,
        },
        {
            shown: 'the side panel closes',
            target: 'sidepanel' as const,
            go: () => sidePanelStateLogic.actions.closeSidePanel(),
            opened: false,
        },
        {
            shown: 'only the search changes beside the side panel',
            target: 'sidepanel' as const,
            go: () => router.actions.replace('/insights/first', { step: 'useful' }, router.values.hashParams),
            opened: true,
        },
    ])('opens a loading prompt only if it is still on its page when $shown', async ({ go, opened, target }) => {
        router.actions.push('/insights/first')
        const logic = aiPromptLogic()
        logic.mount()
        sidePanelStateLogic.mount()
        if (target === 'sidepanel') {
            sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Max)
        }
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
            const launch = openAiPrompt('Explain this insight', { target: target ?? 'scene' })
            go()
            releaseChunk()

            expect(await launch).toBe(opened)
            expect(logic.values.pendingPrompts[target ?? 'scene']?.prompt ?? null).toBe(
                opened ? 'Explain this insight' : null
            )
        } finally {
            loadChunk.mockRestore()
            sidePanelStateLogic.unmount()
            logic.unmount()
        }
    })
})
