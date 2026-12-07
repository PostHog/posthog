import { MOCK_DEFAULT_ORGANIZATION } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import type { DashboardBasicApi } from '@posthog/products-dashboards/frontend/generated/api.schemas'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import * as retryImportModule from 'lib/utils/retryImport'
import { maxGlobalLogic } from 'scenes/max/maxGlobalLogic'
import { maxLogic } from 'scenes/max/maxLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { urls } from 'scenes/urls'

import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { useMocks } from '~/mocks/jest'
import { pinnedDashboardsModel } from '~/models/pinnedDashboardsModel'
import { recentItemsModel } from '~/models/recentItemsModel'
import { FileSystemEntry } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import { aiFirstHomepageLogic } from './aiFirstHomepageLogic'
import { HOMEPAGE_TAB_ID } from './constants'

describe('aiFirstHomepageLogic', () => {
    let logic: ReturnType<typeof aiFirstHomepageLogic.build>

    beforeEach(() => {
        localStorage.clear()
        sessionStorage.clear()
        useMocks({
            get: {
                '/api/environments/:team_id/conversations/': { results: [] },
                '/api/projects/:team_id/dashboards/': { results: [] },
                '/api/projects/:team_id/file_system/': { results: [] },
                '/api/projects/:team_id/file_system_shortcut/': { results: [] },
            },
        })
        initKeaTests()
        featureFlagLogic.mount()
        sidePanelStateLogic.mount()
        logic = aiFirstHomepageLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        sidePanelStateLogic.unmount()
    })

    // Regression guard: on the PostHog AI homepage, a `#panel=max:<prompt>` link should prefill the
    // full-scene chat, not stack a redundant Max side panel on top of it. Without interception the
    // side panel opens (via sidePanelStateLogic's `*` handler) and the prompt never reaches the
    // homepage composer.
    // With the Today rail on, /home renders TodayHome, so this logic must leave the side panel open: closing it
    // made the PostHog AI side panel close as soon as it opened on /home.
    it.each([
        ['consumes it into the full-scene chat', false, 'ai', false],
        ['leaves the side panel open when the Today rail renders /home', true, 'idle', true],
    ])('#panel=max:<prompt> %s', async (_case, todayRailOn, expectedMode, expectedPanelOpen) => {
        if (todayRailOn) {
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.TODAY_RAIL_NAV], {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
            })
        }
        // The one navigation drives both logics: sidePanelStateLogic opens the Max panel, then the
        // homepage handler closes it again and enters AI mode with the prompt prefilled.
        router.actions.push(urls.projectHomepage(), {}, { panel: 'max:what is my dau' })
        await expectLogic(logic).delay(1).toMatchValues({ mode: expectedMode })

        expect(maxLogic({ panelId: HOMEPAGE_TAB_ID }).values.question).toEqual('what is my dau')
        expect(sidePanelStateLogic.values.sidePanelOpen).toBe(expectedPanelOpen)
    })

    // The homepage chat only drives the legacy runtime. Without the handoff, a prompt submitted by a
    // user on the new PostHog AI surface starts a LangGraph conversation that surface never renders,
    // so the submit looks like it did nothing.
    it.each([
        ['legacy view', false, '/project/997/home', 'ai'],
        ['new view', true, '/project/997/ai', 'idle'],
    ])('submitting a prompt on the %s', async (_case, sandboxFlagOn, expectedPathname, expectedMode) => {
        if (sandboxFlagOn) {
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.PHAI_SANDBOX_MODE], {
                [FEATURE_FLAGS.PHAI_SANDBOX_MODE]: true,
            })
        }
        router.actions.push(urls.projectHomepage())

        logic.actions.setQuery('what is my dau')
        logic.actions.submitQuery('ai')
        if (sandboxFlagOn) {
            expect(logic.values.mode).toEqual('idle')
            expect(logic.values.threadStarted).toBe(false)
        }
        await expectLogic(logic).delay(1)

        expect(router.values.location.pathname).toEqual(expectedPathname)
        expect(logic.values.mode).toEqual(expectedMode)
        expect(router.values.searchParams.ask).toBeUndefined()
        expect(aiPromptLogic.values.pendingPrompts.scene?.prompt).toEqual(sandboxFlagOn ? 'what is my dau' : undefined)
    })

    it('keeps a second question in the input while the first one is still being handed off', async () => {
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.PHAI_SANDBOX_MODE], {
            [FEATURE_FLAGS.PHAI_SANDBOX_MODE]: true,
        })
        router.actions.push(urls.projectHomepage())
        aiPromptLogic.mount()
        const realRetryImport = retryImportModule.retryImport
        let releaseChunk = (): void => {}
        const chunkLoaded = new Promise<void>((resolve) => {
            releaseChunk = resolve
        })
        const loadChunk = jest.spyOn(retryImportModule, 'retryImport').mockImplementation(async (factory) => {
            await chunkLoaded
            return realRetryImport(factory)
        })

        try {
            logic.actions.setQuery('what is my dau')
            logic.actions.submitQuery('ai')
            logic.actions.setQuery('what is my wau')
            logic.actions.submitQuery('ai')
            expect(logic.values).toMatchObject({ query: 'what is my wau', mode: 'idle' })
            releaseChunk()
            await expectLogic(logic).toFinishAllListeners()

            expect(aiPromptLogic.values.pendingPrompts.scene?.prompt).toEqual('what is my dau')
            expect(logic.values.query).toEqual('what is my wau')
        } finally {
            loadChunk.mockRestore()
        }
    })

    it.each([
        { shown: 'the homepage unmounts', leave: () => logic.unmount() },
        {
            shown: 'the person switches to search',
            leave: () => {
                logic.actions.setQuery('signups')
                logic.actions.submitQuery('search')
            },
        },
    ])('drops the new-view handoff when $shown while the chunk loads', async ({ leave }) => {
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.PHAI_SANDBOX_MODE], {
            [FEATURE_FLAGS.PHAI_SANDBOX_MODE]: true,
        })
        router.actions.push(urls.projectHomepage())
        aiPromptLogic.mount()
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
            logic.actions.setQuery('what is my dau')
            logic.actions.submitQuery('ai')
            leave()
            releaseChunk()
            await new Promise((resolve) => setImmediate(resolve))

            expect(aiPromptLogic.values.pendingPrompts.scene).toBeNull()
            expect(router.values.location.pathname).toEqual('/project/997/home')
        } finally {
            loadChunk.mockRestore()
            if (!logic.isMounted()) {
                logic.mount()
            }
        }
    })

    // Without the gate, the prompt was sent before the consent wall showed, and the user lost it.
    it('holds an AI prompt in the input until the organization approves AI data processing', async () => {
        organizationLogic.actions.loadCurrentOrganizationSuccess({
            ...MOCK_DEFAULT_ORGANIZATION,
            is_ai_data_processing_approved: false,
        })
        router.actions.push(urls.projectHomepage())

        logic.actions.setQuery('what is my dau')
        logic.actions.submitAiQuery()
        await expectLogic(logic).toMatchValues({
            mode: 'idle',
            threadStarted: false,
            query: 'what is my dau',
            aiConsentRequired: true,
        })

        organizationLogic.actions.loadCurrentOrganizationSuccess({
            ...MOCK_DEFAULT_ORGANIZATION,
            is_ai_data_processing_approved: true,
        })
        logic.actions.submitAiQuery()
        await expectLogic(logic).toMatchValues({ mode: 'ai', threadStarted: true, query: 'what is my dau' })
    })

    it('shares the rail row budget between pinned and recents, and fills suggestions to four', () => {
        const createFileSystemEntries = (prefix: string): FileSystemEntry[] =>
            Array.from({ length: 4 }, (_, index) => ({
                id: `${prefix}-${index}`,
                path: `${prefix} ${index}`,
                type: 'insight',
            }))

        pinnedDashboardsModel.actions.loadPinnedDashboardsSuccess(
            Array.from({ length: 4 }, (_, index) => ({
                id: index,
                name: `Dashboard ${index}`,
                pinned: true,
            })) as DashboardBasicApi[]
        )
        recentItemsModel.actions.loadRecentsSuccess(createFileSystemEntries('Recent'))

        const dashboards = logic.values.gridItems.filter((item) => item.kind === 'dashboard')
        expect(dashboards).toHaveLength(4)
        // A full capped response renders three dashboards and a link to the complete list.
        expect(dashboards[3]).toMatchObject({
            id: 'dashboard-overflow',
            label: 'View all dashboards',
            href: urls.dashboards(),
        })
        // A full pinned section leaves two of the rail's six budgeted rows for recents
        expect(logic.values.gridItems.filter((item) => item.kind === 'recent')).toHaveLength(2)
        const suggestions = logic.values.gridItems.filter((item) => item.kind === 'suggestion')
        expect(suggestions).toHaveLength(4)
        // The recent insights collapse into one insight prompt; static prompts fill the rest
        expect(suggestions.filter((item) => item.source === 'recent')).toHaveLength(1)
        expect(suggestions.filter((item) => item.source === 'static')).toHaveLength(3)
    })

    it('activating a prompt suggestion types it into the input and submits to PostHog AI', async () => {
        const prompt = 'What is my DAU?'
        router.actions.push(urls.projectHomepage())

        jest.useFakeTimers()
        try {
            logic.actions.activateGridItem({
                id: 'suggestion-static-analytics-0',
                label: prompt,
                kind: 'suggestion',
                source: 'static',
                prompt,
            })
            // The prompt animates in character by character rather than appearing at once
            expect(logic.values.query.length).toBeLessThan(prompt.length)
            // Run the typewriter to completion (per-character delays plus the pre-submit pause)
            jest.advanceTimersByTime(10_000)
        } finally {
            jest.useRealTimers()
        }
        await expectLogic(logic).toMatchValues({ mode: 'ai', query: prompt })
    })

    it('typing over the suggestion typewriter cancels it and nothing submits', async () => {
        router.actions.push(urls.projectHomepage())

        jest.useFakeTimers()
        try {
            logic.actions.activateGridItem({
                id: 'suggestion-static-analytics-0',
                label: 'What is my DAU?',
                kind: 'suggestion',
                source: 'static',
                prompt: 'What is my DAU?',
            })
            jest.advanceTimersByTime(100)
            // The user types over the half-typed suggestion: their input must win
            logic.actions.setQuery('my own question')
            jest.advanceTimersByTime(10_000)
        } finally {
            jest.useRealTimers()
        }
        await expectLogic(logic).toMatchValues({ mode: 'idle', query: 'my own question' })
    })

    it('activating a continue-conversation suggestion restores that conversation', async () => {
        router.actions.push(urls.projectHomepage())

        logic.actions.activateGridItem({
            id: 'suggestion-continue-conv-1',
            label: 'Continue "Retention dip"',
            kind: 'suggestion',
            source: 'continue',
            conversationId: 'conv-1',
        })
        await expectLogic(logic).delay(1).toMatchValues({ mode: 'ai' })
        expect(maxLogic({ panelId: HOMEPAGE_TAB_ID }).values.conversationId).toEqual('conv-1')
    })

    it('suggests continuing the newest web sandbox task when it is newer than the last conversation', async () => {
        useMocks({
            get: {
                '/api/environments/:team_id/conversations/': {
                    results: [
                        {
                            id: 'conv-1',
                            title: 'Retention dip investigation',
                            type: 'assistant',
                            status: 'idle',
                            created_at: '2026-01-01T00:00:00Z',
                            updated_at: '2026-01-01T00:00:00Z',
                        },
                    ],
                },
                '/api/projects/:team_id/tasks/': {
                    results: [
                        {
                            id: 'task-1',
                            slug: 'TASK-1',
                            title: 'Find semantic layer users',
                            origin_product: 'posthog_ai',
                            last_activity_at: '2026-02-01T00:00:00Z',
                        },
                    ],
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.PHAI_SANDBOX_MODE], {
            [FEATURE_FLAGS.PHAI_SANDBOX_MODE]: true,
        })
        logic.unmount()
        logic = aiFirstHomepageLogic()
        logic.mount()
        maxGlobalLogic.actions.loadConversationHistory()

        await expectLogic(logic).toFinishAllListeners().toMatchValues({ latestWebTaskLoading: false })
        await expectLogic(maxGlobalLogic).toFinishAllListeners()

        expect(logic.values.suggestionItems[0]).toMatchObject({ source: 'continue', taskId: 'task-1' })
    })

    it('activating a continue suggestion for a sandbox task opens that task on /ai', async () => {
        router.actions.push(urls.projectHomepage())

        logic.actions.activateGridItem({
            id: 'suggestion-continue-task-1',
            label: 'Continue your last conversation',
            kind: 'suggestion',
            source: 'continue',
            taskId: 'task-1',
        })
        await expectLogic(logic).delay(1)

        expect(router.values.location.pathname).toEqual('/project/997/ai')
        expect(router.values.searchParams.task).toEqual('task-1')
        expect(logic.values.mode).toEqual('idle')
    })
})
