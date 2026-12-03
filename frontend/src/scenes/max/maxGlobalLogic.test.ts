import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import api from 'lib/api'

import { aiConsentLogic } from '~/layout/ai/aiConsentLogic'
import { SIDE_PANEL_PANEL_ID } from '~/layout/ai/aiPanelIds'
import { aiShellLogic } from '~/layout/ai/aiShellLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { tasksLogic } from 'products/posthog_ai/frontend/logics/tasksLogic'

import { TOOL_DEFINITIONS, ToolDefinition } from './max-constants'
import { STATIC_TOOLS, maxGlobalLogic } from './maxGlobalLogic'
import { maxLogic } from './maxLogic'
import { MOCK_CONVERSATION, MOCK_CONVERSATION_ID, maxMocks } from './testUtils'

describe('maxGlobalLogic tool definitions', () => {
    it('all tool descriptions start with their name when provided', () => {
        const definitionsToCheck = (
            STATIC_TOOLS as (Pick<ToolDefinition, 'name' | 'description'> & {
                subtools?: Record<string, ToolDefinition>
            })[]
        ).concat(Object.values(TOOL_DEFINITIONS))
        for (const tool of definitionsToCheck) {
            if (tool.subtools) {
                for (const subtool of Object.values(tool.subtools)) {
                    if (subtool.description) {
                        expect(subtool.description.startsWith(subtool.name)).toBe(true)
                    }
                }
            } else if (tool.description) {
                expect(tool.description.startsWith(tool.name)).toBe(true)
            }
        }
    })
})

describe('maxGlobalLogic', () => {
    let logic: ReturnType<typeof maxGlobalLogic.build>

    beforeEach(() => {
        useMocks(maxMocks)
        initKeaTests()
        logic = maxGlobalLogic()
        logic.mount()
    })

    afterEach(() => {
        logic?.unmount()
        jest.restoreAllMocks()
    })

    // Every PostHog AI surface mounts this logic. Mounting it alone must not mount the task list,
    // or every boot fetches tasks, and a boot where the task list cannot build crashes the app.
    it('mounts without mounting the task list', () => {
        expect(logic.isMounted()).toBe(true)
        expect(tasksLogic.findMounted()).toBeNull()
    })

    // Opening a conversation in the side panel must surface it in the side panel chat without
    // replacing the main content. The side panel floats over whatever scene you're on; the rendered
    // scene is chosen by the route, so the page (insight, survey, …) must stay put.
    describe('openSidePanelMax', () => {
        it.each(['/insights/abc123', '/surveys/xyz789'])(
            'opens the conversation in the side panel without replacing the main content on %s',
            async (page) => {
                useMocks({ get: { '/api/environments/:team_id/conversations/:id': MOCK_CONVERSATION } })
                router.actions.push(page)

                await expectLogic(logic, () => {
                    logic.actions.openSidePanelMax(MOCK_CONVERSATION_ID)
                }).toFinishAllListeners()

                const sidePanelMax = maxLogic.findMounted({ panelId: SIDE_PANEL_PANEL_ID })
                expect(sidePanelMax?.values.conversationId).toBe(MOCK_CONVERSATION_ID)
                expect(router.values.location.pathname.endsWith(page)).toBe(true)

                sidePanelMax?.unmount()
            }
        )
    })

    // The conversation detail endpoint can return an empty body; letting that null into
    // conversationHistory crashes every consumer that dereferences entries (e.g. the AI chat nav tab).
    describe('loadConversation', () => {
        it.each([
            { case: 'a conversation already in history', conversationId: MOCK_CONVERSATION_ID },
            { case: 'a conversation not in history', conversationId: 'unknown-conversation-id' },
        ])('keeps history intact when the API returns a null body for $case', async ({ conversationId }) => {
            // Let the mount-time loadConversationHistory settle so it can't overwrite the seeded history
            await expectLogic(logic).toDispatchActions(['loadConversationHistorySuccess'])
            logic.actions.prependOrReplaceConversation(MOCK_CONVERSATION)
            jest.spyOn(api.conversations, 'get').mockResolvedValue(null as any)

            await expectLogic(logic, () => {
                logic.actions.loadConversation(conversationId)
            }).toFinishAllListeners()

            expect(logic.values.conversationHistory).toHaveLength(1)
            expect(logic.values.conversationHistory[0]?.id).toBe(MOCK_CONVERSATION_ID)
        })
    })

    it.each(['history', 'conversation', 'empty conversation'] as const)(
        'discards the %s response after unmount',
        async (request) => {
            await expectLogic(logic).toDispatchActions(['loadConversationHistorySuccess'])

            let finishRequest!: () => void
            if (request === 'history') {
                jest.spyOn(api.conversations, 'list').mockImplementationOnce(
                    () =>
                        new Promise((resolve) => {
                            finishRequest = () => resolve({ results: [MOCK_CONVERSATION] })
                        })
                )
            } else {
                jest.spyOn(api.conversations, 'get').mockImplementationOnce(
                    () =>
                        new Promise((resolve) => {
                            finishRequest = () =>
                                resolve(request === 'conversation' ? MOCK_CONVERSATION : (null as any))
                        })
                )
            }

            await expectLogic(logic, () => {
                if (request === 'history') {
                    logic.actions.loadConversationHistory()
                } else {
                    logic.actions.loadConversation(MOCK_CONVERSATION_ID)
                }
                logic.unmount()
                finishRequest()
            })
                .toFinishAllListeners()
                .toNotHaveDispatchedActions([
                    'loadConversationHistorySuccess',
                    'loadConversationHistoryFailure',
                    'loadConversationSuccess',
                    'loadConversationFailure',
                ])

            expect(logic.isMounted()).toBe(false)
        }
    )

    it('keeps both responses when two conversations load concurrently', async () => {
        await expectLogic(logic).toDispatchActions(['loadConversationHistorySuccess'])

        const ids = ['conversation-a', 'conversation-b']
        const finishRequests: Record<string, () => void> = {}
        jest.spyOn(api.conversations, 'get').mockImplementation(
            (id: string) =>
                new Promise((resolve) => {
                    finishRequests[id] = () => resolve({ ...MOCK_CONVERSATION, id })
                })
        )

        ids.forEach((id) => logic.actions.loadConversation(id))
        for (const id of ids) {
            await expectLogic(logic, () => finishRequests[id]()).toDispatchActions(['loadConversationSuccess'])
        }

        expect(logic.values.conversationHistory.map((c) => c.id)).toEqual(expect.arrayContaining(ids))
    })

    // Consent state (accept/dismiss/request-access) now lives in aiConsentLogic (see aiConsentLogic.test.ts)
    // and is only forwarded here via `connect` so the ~15 existing consumers keep reading it off
    // maxGlobalLogic unchanged. This guards the forwarding wiring itself — a mistake here (e.g. connecting
    // to the wrong source, or a stale value) wouldn't be caught by typechecking, since the shape stays the
    // same either way.
    describe('consent forwarding from aiConsentLogic', () => {
        it('dismissing via maxGlobalLogic updates aiConsentLogic and is reflected back', () => {
            const consent = aiConsentLogic()
            consent.mount()

            // Same underlying state, not two independent copies.
            expect(logic.values.dataProcessingAccepted).toBe(consent.values.dataProcessingAccepted)
            expect(logic.values.dataProcessingDismissed).toBe(false)

            logic.actions.dismissDataProcessing()

            expect(consent.values.dataProcessingDismissed).toBe(true)
            expect(logic.values.dataProcessingDismissed).toBe(true)

            consent.unmount()
        })
    })

    describe('editInsightToolRegistered selector', () => {
        it('returns true when contextual create_insight tool is registered', async () => {
            // Initially should be false (only static tool available)
            await expectLogic(logic).toMatchValues({
                editInsightToolRegistered: false,
            })

            logic.actions.registerTool({
                ...TOOL_DEFINITIONS.create_insight,
                identifier: 'create_insight',
            })

            // Now should be true (contextual tool is registered)
            await expectLogic(logic).toMatchValues({
                editInsightToolRegistered: true,
            })
        })
    })

    // The view mode has one owner, aiShellLogic. A second copy here would let the shell and the Max scene
    // disagree about which surface to show.
    it('shares the view mode with aiShellLogic', () => {
        const shell = aiShellLogic()
        shell.mount()

        logic.actions.setPhaiViewMode('legacy')
        expect(shell.values.phaiViewMode).toBe('legacy')

        shell.actions.setPhaiViewMode('new')
        expect(logic.values.phaiViewMode).toBe('new')

        shell.unmount()
    })

    // A chat and its task are deleted together on the server. Each list only knows about its own
    // delete, so the other list has to be reloaded or the deleted item resurfaces as the other row.
    describe('deleting from the merged list', () => {
        let taskListRequests = 0
        let conversationListRequests = 0
        let tasks: ReturnType<typeof tasksLogic.build>

        beforeEach(async () => {
            useMocks({
                get: {
                    '/api/projects/:team_id/tasks/': () => {
                        taskListRequests += 1
                        return [200, { results: [], count: 0 }]
                    },
                    '/api/environments/:team_id/conversations/': () => {
                        conversationListRequests += 1
                        return [200, { results: [] }]
                    },
                },
                delete: {
                    '/api/environments/:team_id/conversations/:id/': () => [204, null],
                    '/api/projects/:team_id/tasks/:id/': () => [204, null],
                },
            })
            tasks = tasksLogic()
            tasks.mount()
            await expectLogic(tasks).toFinishAllListeners()
            await expectLogic(logic).toFinishAllListeners()
            taskListRequests = 0
            conversationListRequests = 0
        })

        afterEach(() => {
            tasks.unmount()
        })

        it('reloads the chats when a task is deleted', async () => {
            tasks.actions.deleteTask({ taskId: 'task-id' })
            await expectLogic(tasks).toFinishAllListeners()
            await expectLogic(logic).toFinishAllListeners()

            expect(conversationListRequests).toBe(1)
        })

        it('reloads the tasks when a chat is deleted', async () => {
            logic.actions.deleteConversation('conversation-id')
            await expectLogic(logic).toFinishAllListeners()
            await expectLogic(tasks).toFinishAllListeners()

            expect(taskListRequests).toBe(1)
        })
    })

    // A chat made on the legacy view is copied into a task while the task list sits unchanged since
    // mount; without this reload the merged list would hide the chat behind a task row it has not loaded.
    describe('switching to the new view', () => {
        it.each([
            { mode: 'new', reloads: 1 },
            { mode: 'legacy', reloads: 0 },
        ] as const)('reloads the task list $reloads time(s) when switching to $mode', async ({ mode, reloads }) => {
            let taskListRequests = 0
            useMocks({
                get: {
                    '/api/projects/:team_id/tasks/': () => {
                        taskListRequests += 1
                        return [200, { results: [], count: 0 }]
                    },
                },
            })
            const tasks = tasksLogic()
            tasks.mount()
            await expectLogic(tasks).toFinishAllListeners()
            taskListRequests = 0

            logic.actions.setPhaiViewMode(mode)
            await expectLogic(tasks).toFinishAllListeners()

            expect(taskListRequests).toBe(reloads)
            tasks.unmount()
        })
    })
})
