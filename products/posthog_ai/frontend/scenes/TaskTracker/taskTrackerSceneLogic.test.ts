import { waitFor } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getCurrentUserIdOrNone } from 'lib/utils/getAppContext'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { openAiPrompt } from 'lib/utils/openAiPrompt'
import { phaiAiComposerSeedLogic } from 'scenes/max/phaiAiComposerSeedLogic'
import { urls } from 'scenes/urls'

import { aiConsentLogic } from '~/layout/ai/aiConsentLogic'
import { AI_PROMPT_HANDOFF_KEY } from '~/layout/ai/aiPromptRequest'
import { attachedContextLogic } from '~/layout/ai/attachedContextLogic'
import { PENDING_AI_PROMPT_KEY } from '~/layout/ai/pendingAiPrompt'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { todaySpacesLogic } from '~/layout/today/todaySpacesLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AppContext } from '~/types'

import {
    ModelAccessEnumApi,
    type SandboxCustomImageDTOApi,
    type SandboxEnvironmentDTOApi,
    TaskRuntimeEnumApi,
} from 'products/tasks/frontend/generated/api.schemas'

import { runStreamLogic } from '../../api/logics'
import { chatContextLogic } from '../../logics/chatContextLogic'
import { codexBillingLogic } from '../../logics/codexBillingLogic'
import { composerAttachmentsLogic } from '../../logics/composerAttachmentsLogic'
import { composerOverrideLogic } from '../../logics/composerOverrideLogic'
import { composerSeedLogic } from '../../logics/composerSeedLogic'
import { runCancellationLogic } from '../../logics/runCancellationLogic'
import { runInteractionLogic } from '../../logics/runInteractionLogic'
import { TaskDraftPersistence, taskDraftStorageKey } from '../../logics/taskDraftPersistence'
import { taskRunDefaultsLogic } from '../../logics/taskRunDefaultsLogic'
import { taskWarmLogic } from '../../logics/taskWarmLogic'
import { toolStreamEventsLogic } from '../../logics/toolStreamEventsLogic'
import { welcomeOverrideLogic } from '../../logics/welcomeOverrideLogic'
import { OriginProduct, Task, TaskRunEnvironment, TaskRunStatus } from '../../types/taskTypes'
import { uploadRunAttachments, uploadStagedTaskAttachments } from '../../utils/artifactUpload'
import { taskTrackerSceneLogic } from './taskTrackerSceneLogic'

jest.mock('../../utils/artifactUpload', () => ({
    uploadRunAttachments: jest.fn(),
    uploadStagedTaskAttachments: jest.fn(),
}))

const buildTask = (overrides: Partial<Task> = {}): Task => ({
    id: 'task-1',
    task_number: 1,
    slug: 'task-1',
    title: 'Some task',
    description: 'do the thing',
    origin_product: OriginProduct.POSTHOG_AI,
    runtime: TaskRuntimeEnumApi.Acp,
    repository: null,
    github_integration: null,
    signal_report: null,
    json_schema: null,
    internal: false,
    latest_run: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    created_by: null,
    ...overrides,
})

describe('taskTrackerSceneLogic', () => {
    let logic: ReturnType<typeof taskTrackerSceneLogic.build>
    let createBody: Record<string, any> | null
    let runBody: Record<string, any> | null
    let cancelledWarmRuns: string[]
    let toolEvents: ReturnType<typeof toolStreamEventsLogic.build>

    const myConfigResponse = (resolved: Record<string, any> | null): Record<string, any> => ({
        ai_run_preferences: {},
        resolved_ai_run_defaults: resolved ?? {
            runtime_adapter: null,
            model: null,
            reasoning_effort: null,
            source: 'none',
        },
    })

    beforeEach(() => {
        localStorage.clear()
        createBody = null
        runBody = null
        cancelledWarmRuns = []
        useMocks({
            get: {
                '/api/code/invites/check-access/': { has_access: true, has_loops_access: false },
                '/api/projects/:team/tasks/': { results: [], count: 0 },
                '/api/projects/:team/tasks/repositories/': { repositories: [] },
                '/api/projects/:team/tasks/@me/config/': myConfigResponse(null),
                '/api/projects/:team/integrations/': { results: [] },
            },
            post: {
                '/api/projects/:team/tasks/': async ({ request }) => {
                    createBody = (await request.json()) as Record<string, any>
                    return [200, { id: 'new-task', ...createBody }]
                },
                '/api/projects/:team/tasks/:id/run/': async ({ request }) => {
                    runBody = (await request.json()) as Record<string, any>
                    return [200, { id: 'new-task', latest_run: { id: 'run-1' } }]
                },
                '/api/projects/:team/tasks/:taskId/runs/:id/cancel/': ({ params }) => {
                    cancelledWarmRuns.push(params.id as string)
                    return [200, {}]
                },
            },
        })
        initKeaTests()
        // Without PostHog AI 2.0 the scene sends `/tasks` URLs to classic PostHog AI.
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.TASKS, FEATURE_FLAGS.PHAI_SANDBOX_MODE], {
            [FEATURE_FLAGS.TASKS]: true,
            [FEATURE_FLAGS.PHAI_SANDBOX_MODE]: true,
        })
        toolEvents = toolStreamEventsLogic()
        toolEvents.mount()
        toolEvents.actions.registerToolListener('editor', {
            tools: ['create_insight'],
            applyBackTargetId: 'insight-1:activation-1',
            onEvent: jest.fn(),
        })
        logic = taskTrackerSceneLogic()
    })

    afterEach(() => {
        logic?.unmount()
        toolEvents?.unmount()
        jest.useRealTimers()
    })

    it.each([
        { description: '', repository: undefined },
        { description: 'Explain this funnel', repository: undefined },
        { description: '', repository: 'example/project' },
        { description: 'Explain this funnel', repository: 'example/project' },
    ])(
        'warms only without a repository (draft: $description, repository: $repository)',
        async ({ description, repository }) => {
            const warmBodies: Record<string, unknown>[] = []
            useMocks({
                post: {
                    '/api/projects/:team/tasks/warm/': async ({ request }) => {
                        warmBodies.push((await request.json()) as Record<string, unknown>)
                        return [200, { task_id: 'warm-task', run_id: 'warm-run' }]
                    },
                },
            })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.setNewTaskData({
                repositoryConfig: {
                    repository,
                    integrationId: repository ? 1 : undefined,
                    branch: repository ? 'main' : undefined,
                },
            })
            const warm = taskWarmLogic({ panelId: undefined })
            expect(warm.values.warmLease).toBeNull()

            jest.useFakeTimers()
            logic.actions.setComposerFocused(true)
            jest.advanceTimersByTime(700)
            jest.useRealTimers()
            await expectLogic(warm).toFinishAllListeners()

            expect(warmBodies).toEqual(
                repository
                    ? []
                    : [expect.objectContaining({ repository: null, github_integration: null, branch: null })]
            )
            expect(warm.values.warmLease).toEqual(
                repository ? null : expect.objectContaining({ taskId: 'warm-task', runId: 'warm-run' })
            )

            jest.useFakeTimers()
            logic.actions.setComposerFocused(true)
            logic.actions.setNewTaskData({ description })
            jest.advanceTimersByTime(5000)
            jest.useRealTimers()
            await expectLogic(warm).toFinishAllListeners()
            expect(warmBodies).toHaveLength(repository ? 0 : 1)
            expect(cancelledWarmRuns).toEqual([])

            jest.useFakeTimers()
            logic.actions.setComposerFocused(false)
            jest.advanceTimersByTime(5000)
            jest.useRealTimers()
            await expectLogic(warm).toFinishAllListeners()
            expect(cancelledWarmRuns).toEqual(repository || description ? [] : ['warm-run'])

            jest.useFakeTimers()
            logic.actions.setComposerFocused(true)
            jest.advanceTimersByTime(700)
            jest.useRealTimers()
            await expectLogic(warm).toFinishAllListeners()
            expect(warmBodies).toHaveLength(repository ? 0 : 1)
        }
    )

    it.each([
        { target: 'environment:env-1', expected: { sandbox_environment_id: 'env-1' } },
        { target: 'image:img-1', expected: { custom_image_id: 'img-1' } },
    ])('waits for the saved cloud target before warming on focus ($target)', async ({ target, expected }) => {
        let finishConfig!: (response: [number, Record<string, unknown>]) => void
        const config = new Promise<[number, Record<string, unknown>]>((resolve) => {
            finishConfig = resolve
        })
        const warmBodies: Record<string, unknown>[] = []
        useMocks({
            get: { '/api/projects/:team/tasks/@me/config/': () => config },
            post: {
                '/api/projects/:team/tasks/warm/': async ({ request }) => {
                    warmBodies.push((await request.json()) as Record<string, unknown>)
                    return [200, { task_id: 'warm-task', run_id: 'warm-run' }]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.PHAI_QUILL], { [FEATURE_FLAGS.PHAI_QUILL]: true })
        logic.mount()
        logic.actions.setCloudTargets(
            [{ id: 'env-1', name: 'Example environment' } as SandboxEnvironmentDTOApi],
            [{ id: 'img-1', name: 'Example image', status: 'ready' } as SandboxCustomImageDTOApi]
        )
        const warm = taskWarmLogic({ panelId: undefined })

        jest.useFakeTimers()
        logic.actions.setComposerFocused(true)
        await jest.advanceTimersByTimeAsync(700)
        jest.useRealTimers()
        const beforeConfig = [...warmBodies]

        finishConfig([200, { ...myConfigResponse(null), task_defaults: { default_cloud_target: target } }])
        await expectLogic(taskRunDefaultsLogic).toFinishAllListeners()
        expect(beforeConfig).toEqual([])
        await waitFor(() => expect(warmBodies).toEqual([expect.objectContaining(expected)]), { timeout: 5000 })
        await expectLogic(warm).toFinishAllListeners()
        expect(warm.values.warmLease).toMatchObject({ taskId: 'warm-task', runId: 'warm-run' })
    })

    it('releases an unused warm run when a repository is attached', async () => {
        useMocks({
            post: {
                '/api/projects/:team/tasks/warm/': () => [200, { task_id: 'warm-task', run_id: 'warm-run' }],
            },
        })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        const warm = taskWarmLogic({ panelId: undefined })

        jest.useFakeTimers()
        logic.actions.setComposerFocused(true)
        jest.advanceTimersByTime(700)
        jest.useRealTimers()
        await expectLogic(warm).toFinishAllListeners()
        expect(warm.values.warmLease).not.toBeNull()

        await expectLogic(logic, () =>
            logic.actions.setNewTaskData({ repositoryConfig: { repository: 'example/project', integrationId: 1 } })
        ).toFinishAllListeners()
        await expectLogic(warm).toFinishAllListeners()

        expect(warm.values.warmLease).toBeNull()
        expect(cancelledWarmRuns).toEqual(['warm-run'])
    })

    it.each([true, false])('resets the warm budget only after a successful cold run (success: %s)', async (success) => {
        let warmCalls = 0
        useMocks({
            post: {
                '/api/projects/:team/tasks/warm/': () => {
                    warmCalls++
                    return [200, {}]
                },
                '/api/projects/:team/tasks/:id/run/': () =>
                    success ? [200, { run: { id: 'cold-run' } }] : [500, { detail: 'Run failed' }],
            },
        })
        logic.mount()
        const warm = taskWarmLogic({ panelId: undefined })
        logic.actions.setNewTaskData({ description: 'First draft' })
        await expectLogic(logic).toFinishAllListeners()
        await expectLogic(warm, () => warm.actions.prewarm({ branch: null })).toFinishAllListeners()
        expect(warmCalls).toBe(1)
        await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()
        await expectLogic(warm, () => warm.actions.prewarm({ branch: null })).toFinishAllListeners()
        expect(warmCalls).toBe(success ? 2 : 1)
    })

    describe('file attachments', () => {
        let attachments: ReturnType<typeof composerAttachmentsLogic.build>

        beforeEach(() => {
            attachments = composerAttachmentsLogic({ attachmentsKey: 'scene' })
            attachments.mount()
            attachments.actions.addFiles([new File(['a'], 'rows.csv')])
        })

        afterEach(() => {
            attachments.unmount()
        })

        // With no warm lease the create must give up warm reuse, which it does by leaving `branch` off.
        it('stages the files on the cold task and attaches them to its run', async () => {
            ;(uploadStagedTaskAttachments as jest.Mock).mockResolvedValue(['art-1'])
            router.actions.push('/tasks/new')
            logic.mount()
            logic.actions.setNewTaskData({ description: 'Why does this chart look wrong?' })
            await expectLogic(logic).toFinishAllListeners()
            await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

            expect(createBody).not.toHaveProperty('branch')
            expect(uploadStagedTaskAttachments).toHaveBeenCalledWith('997', 'new-task', [expect.any(File)])
            expect(runBody?.pending_user_artifact_ids).toEqual(['art-1'])
            expect(attachments.values.attachments).toEqual([])
            expect(attachments.values.uploading).toBe(false)
        })

        it('keeps the files staged and never starts the run when the upload fails', async () => {
            ;(uploadStagedTaskAttachments as jest.Mock).mockRejectedValue(new Error('S3 said no'))
            router.actions.push('/tasks/new')
            logic.mount()
            logic.actions.setNewTaskData({ description: 'Why does this chart look wrong?' })
            await expectLogic(logic).toFinishAllListeners()
            await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

            expect(runBody).toBeNull()
            expect(attachments.values.attachments).toHaveLength(1)
            expect(attachments.values.uploading).toBe(false)
        })

        it('hands a leased warm run back when the upload to it fails', async () => {
            ;(uploadRunAttachments as jest.Mock).mockRejectedValue(new Error('S3 said no'))
            const warm = taskWarmLogic({ panelId: undefined })
            warm.mount()
            warm.actions.setWarmLease({ key: 'k', taskId: 'warm-task', runId: 'warm-run' })
            router.actions.push('/tasks/new')
            logic.mount()
            logic.actions.setNewTaskData({ description: 'Why does this chart look wrong?' })
            await expectLogic(logic).toFinishAllListeners()
            await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

            expect(cancelledWarmRuns).toEqual(['warm-run'])
            warm.unmount()
        })
    })

    it('still offers a warm run its branch when nothing is attached', async () => {
        router.actions.push('/tasks/new')
        logic.mount()
        logic.actions.setNewTaskData({ description: 'Summarize a sample funnel' })
        await expectLogic(logic).toFinishAllListeners()
        await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

        expect(createBody).toHaveProperty('branch', null)
        expect(uploadStagedTaskAttachments).not.toHaveBeenCalled()
        expect(runBody).not.toHaveProperty('pending_user_artifact_ids')
    })

    // An Inbox task link must still open its transcript without 2.0. The Tasks flag alone does not grant the composer,
    // because the server decides 2.0 from one flag.
    it.each([
        ['/tasks', '/ai', {}],
        ['/tasks/new', '/ai', {}],
        ['/tasks/new', '/ai', { [FEATURE_FLAGS.TASKS]: true }],
        ['/tasks/a1b2c3d4-0000-4000-8000-000000000001', '/tasks/a1b2c3d4-0000-4000-8000-000000000001', {}],
    ])('without PostHog AI 2.0, %s lands on %s (flags %j)', async (start, expected, flags) => {
        featureFlagLogic.actions.setFeatureFlags(Object.keys(flags), flags)
        logic.mount()
        router.actions.push(start)
        await expectLogic(logic).toFinishAllListeners()

        expect(router.values.location.pathname).toBe(`/project/997${expected}`)
    })

    it.each([
        ['/ai', '/ai', { task: 'new-task' }],
        ['/tasks/new', '/tasks/new-task', {}],
    ])('keeps a newly created task in its host at %s', async (start, pathname, searchParams) => {
        router.actions.push(start)
        logic.mount()
        logic.actions.setNewTaskData({ description: 'Summarize a sample funnel' })
        await expectLogic(logic).toFinishAllListeners()
        await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

        expect(router.values.location.pathname).toBe(`/project/997${pathname}`)
        expect(router.values.searchParams).toEqual(searchParams)
        expect(logic.values.activeCreation).toMatchObject({ taskId: 'new-task', runId: 'run-1' })

        router.actions.push('/ai?task=another-task')
        expect(logic.values.activeCreation).toBeNull()
    })

    // Regression coverage: under the shared navigation a task or a chat is opened through the query
    // string, so a pending creation that only remembered the pathname stayed attached, and the
    // success navigation then pulled the user off the page they had just opened.
    it.each([
        ['another task', '/ai?task=another-task', { task: 'another-task' }],
        ['a chat', '/ai?chat=another-chat', { chat: 'another-chat' }],
    ])(
        'releases a pending creation when %s is opened from the same page',
        async (_name, destination, expectedParams) => {
            let finishCreation!: (response: [number, Record<string, unknown>]) => void
            const creation = new Promise<[number, Record<string, unknown>]>((resolve) => {
                finishCreation = resolve
            })
            useMocks({ post: { '/api/projects/:team/tasks/': () => creation } })
            router.actions.push('/ai')
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.setNewTaskData({ description: 'Summarize a sample funnel' })
            logic.actions.submitNewTask()

            router.actions.push(destination)
            expect(logic.values.activeCreation).toBeNull()

            await expectLogic(logic, () =>
                finishCreation([200, { id: 'new-task', latest_run: { id: 'run-1' } }])
            ).toFinishAllListeners()

            expect(router.values.location.pathname).toBe('/project/997/ai')
            expect(router.values.searchParams).toEqual(expectedParams)
        }
    )

    it.each([
        [null, ''],
        ['/tasks/another-task', ''],
        ['/tasks/another-task', 'A different task'],
        ['/activity/events', ''],
    ] as const)(
        'handles a startup stop and draft when navigating to %s with a new draft=%s',
        async (destination, newDraft) => {
            let finishCreation!: (response: [number, Record<string, unknown>]) => void
            const creation = new Promise<[number, Record<string, unknown>]>((resolve) => {
                finishCreation = resolve
            })
            let createdTasks: Task[] = []
            useMocks({
                get: {
                    '/api/projects/:team/tasks/': () => [200, { results: createdTasks, count: createdTasks.length }],
                },
                post: { '/api/projects/:team/tasks/': () => creation },
            })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            router.actions.push('/tasks/new')
            logic.actions.setNewTaskData({ description: 'A synthetic task' })
            logic.actions.submitNewTask()
            const streamKey = logic.values.activeCreation!.streamKey
            expect(runStreamLogic({ streamKey }).values.threadItems).toEqual([
                expect.objectContaining({ type: 'human_message', text: 'A synthetic task' }),
            ])
            expect(runStreamLogic({ streamKey }).values.streamPhase).toBe('provisioning')
            const cancellation = runCancellationLogic({ streamKey })
            const unmount = cancellation.mount()
            try {
                cancellation.actions.requestCancellation()
                logic.actions.setStartupDraft('A follow-up draft')
                if (destination) {
                    router.actions.push(destination)
                }
                if (newDraft) {
                    router.actions.push('/tasks/new')
                    logic.actions.setNewTaskData({ description: newDraft })
                }
                createdTasks = [buildTask({ id: 'new-task', description: 'A synthetic task' })]
                await expectLogic(logic, () =>
                    finishCreation([
                        200,
                        {
                            id: 'new-task',
                            latest_run: { id: 'run-1' },
                        },
                    ])
                ).toFinishAllListeners()
                if (destination) {
                    expect(logic.values.activeCreation).toBeNull()
                    expect(cancellation.values.cancellationState).toBeNull()
                    expect(router.values.location.pathname).toContain(newDraft ? '/tasks/new' : destination)
                    expect(toolEvents.values.applyBackTargetClaims[streamKey]).toBeUndefined()
                } else {
                    expect(logic.values.activeCreation).toEqual({
                        streamKey,
                        interactionKey: streamKey,
                        composerWasFocused: false,
                        taskId: 'new-task',
                        runId: 'run-1',
                        draft: 'A follow-up draft',
                    })
                    expect(cancellation.values.cancellationState).toBe('waiting')
                }
                expect(logic.values.newTaskData.description).toBe(newDraft)
                expect(logic.values.isSubmittingTask).toBe(false)
                await waitFor(() => expect(logic.values.tasks).toEqual(createdTasks))
            } finally {
                unmount()
            }
        }
    )

    it('loads PostHog Desktop access and exposes it to the task UI', async () => {
        logic.mount()

        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.hasDesktopAccess).toBe(true)

        logic.actions.loadDesktopAccessSuccess({ has_access: false, has_loops_access: false })
        expect(logic.values.hasDesktopAccess).toBe(false)
    })

    it.each(['task', 'run', 'missing_run'] as const)(
        'restores the composer and startup draft when %s creation fails',
        async (failure) => {
            let finishRequest!: () => void
            const request = new Promise<void>((resolve) => {
                finishRequest = resolve
            })
            useMocks({
                post: {
                    '/api/projects/:team/tasks/': async () => {
                        if (failure === 'task') {
                            await request
                            return [500, { detail: 'Task creation failed' }]
                        }
                        return [201, { id: 'new-task', latest_run: null }]
                    },
                    '/api/projects/:team/tasks/:id/run/': async () => {
                        await request
                        return failure === 'run'
                            ? [500, { detail: 'Run creation failed' }]
                            : [200, { id: 'new-task', latest_run: null }]
                    },
                },
            })
            logic.mount()
            router.actions.push('/tasks/new')
            logic.actions.setNewTaskData({
                description: 'Explain the example chart',
                seedContextItems: [{ type: 'skill', key: 'example-skill' }],
            })
            logic.actions.submitNewTask()
            const streamKey = logic.values.activeCreation!.streamKey
            expect(runStreamLogic({ streamKey }).values.streamPhase).toBe('provisioning')
            const interaction = runInteractionLogic.findMounted(streamKey)!
            interaction.actions.enableTaskDraftPersistence('user-1', 997)
            interaction.actions.setComposerFormValues({ draft: 'Include a weekly comparison' })
            interaction.actions.submitComposerForm()
            interaction.actions.setComposerFormValues({ draft: 'Also include a chart' })

            if (failure !== 'task') {
                await waitFor(() =>
                    expect(new TaskDraftPersistence(taskDraftStorageKey('user-1', 997, 'new-task')).restore()).toEqual({
                        draft: 'Explain the example chart\n\nInclude a weekly comparison\n\nAlso include a chart',
                        recovery: 'unconfirmed',
                    })
                )
            }

            await expectLogic(logic, finishRequest).toFinishAllListeners()

            expect(logic.values.activeCreation).toBeNull()
            expect(logic.values.newTaskData.description).toBe(
                'Explain the example chart\n\nInclude a weekly comparison\n\nAlso include a chart'
            )
            expect(logic.values.newTaskData.seedContextItems).toEqual([{ type: 'skill', key: 'example-skill' }])
            expect(logic.values.isSubmittingTask).toBe(false)
            expect(router.values.location.pathname).toContain('/tasks/new')
            expect(toolEvents.values.applyBackTargetClaims[streamKey]).toBeUndefined()
        }
    )

    // A page can still show 2.0 after the server stopped allowing it. The refused message must reach classic
    // PostHog AI without passing through the URL, and the switch must also hold in an OAuth session, which
    // has no server-rendered app context.
    it.each([
        ['with the server-rendered decision', true],
        ['without an app context', false],
    ])('hands a send the server refuses to classic PostHog AI %s', async (_, hasAppContext) => {
        const originalAppContext = window.POSTHOG_APP_CONTEXT
        window.POSTHOG_APP_CONTEXT = hasAppContext
            ? ({ ...originalAppContext, posthog_ai_access: true } as AppContext)
            : undefined
        useMocks({
            post: {
                '/api/projects/:team/tasks/': () => [
                    403,
                    { type: 'permission_denied', code: 'task_unavailable', error: "This task isn't available to you." },
                ],
            },
        })
        try {
            logic.mount()
            router.actions.push('/tasks/new')
            logic.actions.setNewTaskData({ description: 'Explain the example chart' })
            await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

            expect(featureFlagLogic.values.featureFlags[FEATURE_FLAGS.PHAI_SANDBOX_MODE]).toBe(false)
            expect(removeProjectIdIfPresent(router.values.location.pathname)).toBe('/ai')
            expect(router.values.searchParams).toEqual({})
            expect(JSON.parse(sessionStorage.getItem(PENDING_AI_PROMPT_KEY) ?? '{}')).toMatchObject({
                prompt: 'Explain the example chart',
            })
        } finally {
            window.POSTHOG_APP_CONTEXT = originalAppContext
            sessionStorage.clear()
        }
    })

    // PostHog AI can run without a repo: a description-only submit must still create and run the task with a
    // null repository, not bail. Guards against re-adding a "Repository is required" gate on the send path.
    it('creates and runs a task with no repository selected', async () => {
        logic.mount()
        logic.actions.setNewTaskData({ description: 'do the thing' })
        logic.actions.submitNewTask()

        await expectLogic(logic).toFinishAllListeners()

        expect(createBody).toMatchObject({
            description: 'do the thing',
            origin_product: OriginProduct.POSTHOG_AI,
            repository: null,
            github_integration: null,
        })
        // Only a host that passes `channelId` files the task in a channel.
        expect(createBody).not.toHaveProperty('channel')
        // Interactive so the sandbox event stream survives across turns (follow-ups stream), and the
        // typed message is seeded as turn 1 (interactive runs boot with the agent pulling it from run
        // state). Dropping either regresses follow-up streaming / loses the first prompt.
        expect(runBody).toMatchObject({
            mode: 'interactive',
            // Both runtimes default to Auto, so a new task starts working without a plan approval.
            initial_permission_mode: 'auto',
            pending_user_message: 'do the thing',
        })
        const streamKey = logic.values.activeCreation?.streamKey
        expect(streamKey).not.toBeUndefined()
        expect(toolEvents.values.applyBackTargetClaims[streamKey!]).toEqual([
            { targetId: 'insight-1:activation-1', tools: ['create_insight'] },
        ])
        expect(router.values.location.pathname).toContain('/tasks/new-task')
    })

    it.each([
        ['a picked environment', 'environment:env-1', null, true, true, { sandbox_environment_id: 'env-1' }],
        ['a picked image', 'image:img-1', null, true, true, { custom_image_id: 'img-1' }],
        ['the starred environment', undefined, 'environment:env-1', true, true, { sandbox_environment_id: 'env-1' }],
        [
            'the starred environment while the lists load',
            undefined,
            'environment:env-1',
            false,
            true,
            { sandbox_environment_id: 'env-1' },
        ],
        [
            'the starred environment when the task goes out before the config loads',
            undefined,
            'environment:env-1',
            true,
            false,
            { sandbox_environment_id: 'env-1' },
        ],
        ['no deleted starred environment', undefined, 'environment:env-gone', true, true, {}],
        ['no environment once the default is picked', null, 'environment:env-1', true, true, {}],
    ])('sends %s with the task and its run', async (_case, picked, starred, listsLoaded, configFirst, expected) => {
        useMocks({
            get: {
                '/api/projects/:team/tasks/@me/config/': {
                    ...myConfigResponse(null),
                    task_defaults: { default_cloud_target: starred },
                },
            },
        })
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.PHAI_QUILL], { [FEATURE_FLAGS.PHAI_QUILL]: true })
        logic.mount()
        if (configFirst) {
            await expectLogic(taskRunDefaultsLogic).toFinishAllListeners()
        }
        if (listsLoaded) {
            logic.actions.setCloudTargets(
                [{ id: 'env-1', name: 'Locked down' } as SandboxEnvironmentDTOApi],
                [{ id: 'img-1', name: 'Node image', status: 'ready' } as SandboxCustomImageDTOApi]
            )
        }
        if (picked !== undefined) {
            logic.actions.pickCloudTarget(picked)
        }
        logic.actions.setNewTaskData({ description: 'do the thing' })
        logic.actions.submitNewTask()

        await expectLogic(logic).toFinishAllListeners()

        const targetOf = (body: Record<string, any> | null): Record<string, any> => ({
            sandbox_environment_id: body?.sandbox_environment_id,
            custom_image_id: body?.custom_image_id,
        })
        expect(targetOf(createBody)).toEqual(expected)
        expect(targetOf(runBody)).toEqual(expected)
    })

    it('applies a star saved after the config loaded before the composer mounted', async () => {
        useMocks({
            get: {
                '/api/projects/:team/tasks/@me/config/': {
                    ...myConfigResponse(null),
                    task_defaults: {
                        start_in_plan_mode: null,
                        auto_publish_cloud_runs: null,
                        default_cloud_target: null,
                    },
                },
            },
            post: {
                '/api/projects/:team/tasks/@me/config/task_defaults/': async ({ request }) => [
                    200,
                    { start_in_plan_mode: null, auto_publish_cloud_runs: null, ...((await request.json()) as object) },
                ],
            },
        })
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.PHAI_QUILL], { [FEATURE_FLAGS.PHAI_QUILL]: true })
        taskRunDefaultsLogic.mount()
        await expectLogic(taskRunDefaultsLogic, () =>
            taskRunDefaultsLogic.actions.loadMyConfig()
        ).toFinishAllListeners()
        logic.mount()
        logic.actions.setCloudTargets([{ id: 'env-1', name: 'Locked down' } as SandboxEnvironmentDTOApi], [])

        logic.actions.toggleFavoriteCloudTarget('environment:env-1')
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.selectedCloudTarget).toBe('environment:env-1')
    })

    // The backend strips `pending_user_message` and echoes the stripped text. An optimistic bubble that keeps
    // the trailing whitespace never matches that echo, so the first message rendered twice.
    it('sends and echoes the first message without surrounding whitespace', async () => {
        logic.mount()
        logic.actions.setNewTaskData({ description: '  do the thing \n' })
        logic.actions.submitNewTask()
        const streamKey = logic.values.activeCreation!.streamKey
        expect(runStreamLogic({ streamKey }).values.threadItems).toEqual([
            expect.objectContaining({ type: 'human_message', text: 'do the thing' }),
        ])

        await expectLogic(logic).toFinishAllListeners()

        expect(createBody).toMatchObject({ description: 'do the thing' })
        expect(runBody).toMatchObject({ pending_user_message: 'do the thing' })
        expect(logic.values.newTaskData.description).toBe('')
    })

    describe('task defaults', () => {
        const useTaskDefaultsMocks = (): void => {
            useMocks({
                get: {
                    '/api/projects/:team/tasks/@me/config/': {
                        ...myConfigResponse(null),
                        task_defaults: { start_in_plan_mode: true, auto_publish_cloud_runs: true },
                    },
                },
            })
        }

        it.each([
            ['on', true, 'plan', true],
            ['off', false, 'auto', undefined],
        ])(
            'applies the stored defaults to a new task with today-rail-nav %s',
            async (_state, flagOn, expectedMode, expectedAutoPublish) => {
                useTaskDefaultsMocks()
                featureFlagLogic.mount()
                featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.TODAY_RAIL_NAV], {
                    [FEATURE_FLAGS.TODAY_RAIL_NAV]: flagOn,
                })
                logic.mount()
                await expectLogic(taskRunDefaultsLogic).toFinishAllListeners()
                logic.actions.setNewTaskData({ description: 'do the thing' })
                logic.actions.submitNewTask()

                await expectLogic(logic).toFinishAllListeners()

                expect(runBody?.initial_permission_mode).toBe(expectedMode)
                expect(runBody?.auto_publish).toBe(expectedAutoPublish)
                expect(createBody?.auto_publish).toBe(expectedAutoPublish)
            }
        )

        it.each([
            ['a picked mode', 'default' as const, 'default'],
            ['a model change alone', null, 'plan'],
        ])('sends the right mode after %s', async (_case, pickedMode, expectedMode) => {
            useTaskDefaultsMocks()
            featureFlagLogic.mount()
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.TODAY_RAIL_NAV], {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
            })
            logic.mount()
            logic.actions.setNewTaskData({
                description: 'do the thing',
                model: 'claude-opus-5-5',
                permissionMode: 'auto',
            })
            if (pickedMode) {
                logic.actions.pickPermissionMode(pickedMode)
            }
            await expectLogic(taskRunDefaultsLogic).toFinishAllListeners()
            logic.actions.submitNewTask()

            await expectLogic(logic).toFinishAllListeners()

            expect(runBody?.initial_permission_mode).toBe(expectedMode)
        })
    })

    // A warm sandbox is adopted inside `tasks/create`, which returns the activated Run as `latest_run`.
    // Issuing the usual run-create on top would strand that warm sandbox and cold-boot a second one —
    // exactly the ~16s the warm existed to avoid. The create must also carry the warm-reuse hints, since
    // the backend never even attempts a match unless `branch` is present as a key.
    it.each([false, true])('targets a capable warm and skips a second run (mutable: %s)', async (mutable) => {
        useMocks({
            post: {
                '/api/projects/:team/tasks/': async ({ request }) => {
                    createBody = (await request.json()) as Record<string, any>
                    return [200, { id: 'new-task', latest_run: { id: 'warm-run-1' } }]
                },
                '/api/projects/:team/tasks/:id/run/': async ({ request }) => {
                    runBody = (await request.json()) as Record<string, any>
                    return [200, { id: 'new-task', latest_run: { id: 'run-1' } }]
                },
            },
        })
        logic.mount()
        logic.actions.setNewTaskData({ description: 'do the thing' })
        const warm = taskWarmLogic({ panelId: undefined })
        warm.actions.setWarmLease({
            key: 'k',
            taskId: 'warm-task',
            runId: 'warm-run-1',
            permissionModeMutable: mutable,
        })
        logic.actions.submitNewTask()

        await expectLogic(logic).toFinishAllListeners()

        expect(createBody).toMatchObject({
            branch: null,
            initial_permission_mode: 'auto',
            pending_user_message: 'do the thing',
        })
        // An untouched selection defers the model triple to the backend, which resolves the
        // stored default for warm matching the same way the warm was provisioned.
        expect(createBody?.model).toBeUndefined()
        expect(createBody?.runtime_adapter).toBeUndefined()
        expect(createBody?.warm_run_id).toBe(mutable ? 'warm-run-1' : undefined)
        expect(createBody?.warm_submission_id).toEqual(mutable ? expect.any(String) : undefined)
        expect(runBody).toBeNull()
        expect(logic.values.activeCreation?.runId).toBe('warm-run-1')
    })

    test.each([false, true])(
        'keeps loading, the draft, and unsent context until warm activation succeeds (automatic retry: %s)',
        async (automaticRetry) => {
            const requests: { body: Record<string, unknown>; token: string | null }[] = []
            let finishActivation!: () => void
            let requestStarted!: () => void
            const started = new Promise<void>((resolve) => {
                requestStarted = resolve
            })
            const response = new Promise<void>((resolve) => {
                finishActivation = resolve
            })
            useMocks({
                post: {
                    '/api/projects/:team/tasks/': async ({ request }) => {
                        createBody = (await request.json()) as Record<string, unknown>
                        requests.push({ body: createBody, token: request.headers.get('X-PostHog-Warm-Retry') })
                        if (automaticRetry && requests.length === 4) {
                            return [201, { id: 'warm-task', latest_run: { id: 'warm-run' } }]
                        }
                        requestStarted()
                        await response
                        return [
                            503,
                            {
                                code: 'warm_run_activation_unavailable',
                                ...(automaticRetry ? { retry_token: 'synthetic-retry-token' } : {}),
                                error: "Couldn't start this run yet. Please try again.",
                            },
                        ]
                    },
                },
            })
            const toast = jest.spyOn(lemonToast, 'error')
            logic.mount()
            attachedContextLogic().actions.registerContext('scene', [{ type: 'insight', key: 'sig', label: 'Signups' }])
            logic.actions.setNewTaskData({ description: 'Inspect the example chart' })
            logic.actions.submitNewTask()
            await started

            expect(logic.values.isSubmittingTask).toBe(true)
            expect(logic.values.activeCreation).not.toBeNull()
            expect(logic.values.newTaskData.description).toBe('Inspect the example chart')
            expect(attachedContextLogic().values.sentContextKeysByTask).toEqual({})
            logic.actions.submitNewTask()
            const firstBody = createBody

            jest.useFakeTimers({ advanceTimers: true })
            try {
                await expectLogic(logic, finishActivation).toFinishAllListeners()
            } finally {
                jest.useRealTimers()
            }

            if (automaticRetry) {
                expect(requests).toEqual([
                    { body: firstBody, token: null },
                    ...Array.from({ length: 3 }, () => ({ body: firstBody, token: 'synthetic-retry-token' })),
                ])
                expect(runBody).toBeNull()
                expect(logic.values.activeCreation?.runId).toBe('warm-run')
                expect(logic.values.isSubmittingTask).toBe(false)
                expect(logic.values.newTaskData.description).toBe('')
                expect(attachedContextLogic().values.sentContextKeysByTask['warm-task']).toEqual(['insight:sig'])
                expect(toast).not.toHaveBeenCalled()
                toast.mockRestore()
                return
            }

            expect(logic.values.isSubmittingTask).toBe(false)
            expect(logic.values.activeCreation).toBeNull()
            expect(logic.values.newTaskData.description).toBe('Inspect the example chart')
            expect(attachedContextLogic().values.sentContextKeysByTask).toEqual({})
            expect(toast).toHaveBeenCalledWith("Couldn't start this run yet. Please try again.")

            useMocks({
                post: {
                    '/api/projects/:team/tasks/': async ({ request }) => {
                        createBody = (await request.json()) as Record<string, unknown>
                        return [201, { id: 'warm-task', latest_run: { id: 'warm-run' } }]
                    },
                },
            })
            await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

            expect(createBody).toEqual(firstBody)
            expect(runBody).toBeNull()
            expect(logic.values.activeCreation?.runId).toBe('warm-run')
            expect(logic.values.isSubmittingTask).toBe(false)
            expect(logic.values.newTaskData.description).toBe('')
            expect(attachedContextLogic().values.sentContextKeysByTask['warm-task']).toEqual(['insight:sig'])
            toast.mockRestore()
        }
    )

    it('toasts the active-session cap refusal and keeps the draft', async () => {
        const detail =
            'You already have 10 cloud sandboxes running. Wait for one to finish or stop one, then try again.'
        useMocks({
            post: {
                '/api/projects/:team/tasks/:id/run/': () => [400, { detail, code: 'active_session_cap' }],
            },
        })
        const toast = jest.spyOn(lemonToast, 'error')
        logic.mount()
        logic.actions.setNewTaskData({ description: 'Inspect the example chart' })
        await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

        expect(toast).toHaveBeenCalledWith(detail)
        expect(logic.values.isSubmittingTask).toBe(false)
        expect(logic.values.newTaskData.description).toBe('Inspect the example chart')
        toast.mockRestore()
    })

    it.each([
        { grouped: false, sourceOpen: true, preview: false },
        { grouped: true, sourceOpen: true, preview: false },
        { grouped: false, sourceOpen: false, preview: false },
        { grouped: true, sourceOpen: false, preview: false },
        { grouped: false, sourceOpen: false, preview: true },
    ])(
        'does not send dismissed handoff context, grouped $grouped, source open $sourceOpen, preview $preview',
        async ({ grouped, sourceOpen, preview }) => {
            logic.mount()
            const contextItems = [
                {
                    type: 'insight',
                    key: 'removed-demo',
                    label: 'Removed demo',
                    dismissGroup: grouped ? 'demo' : undefined,
                    previewHtml: preview ? '<p>Demo preview</p>' : undefined,
                },
                { type: 'insight', key: 'kept-demo', label: 'Kept demo' },
                ...(grouped
                    ? [{ type: 'text', value: 'Sample draft context', hidden: true, dismissGroup: 'demo' }]
                    : []),
            ]
            if (sourceOpen) {
                attachedContextLogic.actions.registerContext('demo', contextItems)
            }
            composerSeedLogic().actions.setSeed({ prompt: 'Explain this chart', autoSubmit: false, contextItems })
            const context = chatContextLogic()
            const shown = [...context.values.chips, ...logic.values.seedChips]
            expect(shown.map(({ id }) => id)).toEqual(['insight:removed-demo', 'insight:kept-demo'])
            expect(attachedContextLogic.values.contextItems).toHaveLength(sourceOpen ? contextItems.length : 0)
            context.actions.removeChip(shown[0])

            await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

            expect(runBody?.pending_user_message).toContain('kept-demo')
            expect(runBody?.pending_user_message).not.toContain('removed-demo')
            expect(runBody?.pending_user_message).not.toContain('Sample draft context')
        }
    )

    it('does not send handed-off context whose single chip was removed as a pick', async () => {
        logic.mount()
        const item = { type: 'insight', key: 'private-insight', label: 'Private insight' }
        composerSeedLogic().actions.setSeed({ prompt: 'Explain this chart', autoSubmit: false, contextItems: [item] })
        attachedContextLogic.actions.pickItem(item)
        const context = chatContextLogic()
        const shown = [...context.values.chips, ...logic.values.seedChips]
        expect(shown.map(({ id }) => id)).toEqual(['insight:private-insight'])
        context.actions.removeChip(shown[0])

        await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

        expect(runBody?.pending_user_message).not.toContain('private-insight')
    })

    it.each([
        { shown: 'a handed-off seed', autoSubmit: true, typed: undefined, expected: 'request-1' },
        { shown: 'a handed-off draft sent as is', autoSubmit: false, typed: undefined, expected: 'request-1' },
        { shown: 'a handed-off draft sent after an edit', autoSubmit: false, typed: 'why?', expected: undefined },
        { shown: 'a typed message', autoSubmit: undefined, typed: 'why the drop?', expected: undefined },
    ])('tags the run that $shown starts with its handoff request', async ({ autoSubmit, typed, expected }) => {
        logic.mount()
        await expectLogic(logic, () => {
            if (autoSubmit !== undefined) {
                composerSeedLogic().actions.setSeed({
                    prompt: 'why the drop?',
                    autoSubmit,
                    handoffRequestId: 'request-1',
                })
            }
            if (!autoSubmit) {
                if (typed) {
                    logic.actions.setNewTaskData({ description: typed })
                }
                logic.actions.submitNewTask()
            }
        }).toDispatchActions([
            (action) =>
                action.type === logic.actionTypes.setActiveCreation &&
                action.payload.creation.handoffRequestId === expected,
        ])
    })

    // The seeded first message wraps the on-screen context, and the wrapped non-text refs must be marked
    // sent under the created task's id — otherwise the run's first follow-up (sent via
    // `runInteractionLogic`, which prunes against the task-scoped store) re-wraps the same refs.
    it.each(['scene', 'seed', 'both', 'duplicate'])(
        'marks %s context sent for the created task without adding it to later sends',
        async (source) => {
            logic.mount()
            const contextItems = [
                { type: 'insight', key: 'sig', label: 'Signups' },
                { type: 'text', value: 'always resend me' },
            ]
            if (source !== 'seed') {
                attachedContextLogic().actions.registerContext(
                    'scene',
                    source === 'both' ? [{ type: 'insight', key: 'scene-sig', label: 'Scene signups' }] : contextItems
                )
            }
            if (source === 'scene') {
                logic.actions.setNewTaskData({ description: 'why the drop?' })
                logic.actions.submitNewTask()
            } else {
                composerSeedLogic().actions.setSeed({ prompt: 'why the drop?', autoSubmit: true, contextItems })
            }

            await expectLogic(logic).toFinishAllListeners()

            expect(runBody?.pending_user_message).toContain('<posthog_untrusted_context>')
            expect(runBody?.pending_user_message).toContain('- insight sig ("Signups")')
            expect(runBody!.pending_user_message.split('- insight sig ("Signups")')).toHaveLength(2)
            expect(runBody?.pending_user_message).toContain(
                source === 'both' ? '- insight scene-sig ("Scene signups")' : '- insight sig ("Signups")'
            )
            expect(createBody?.description).toBe('why the drop?')
            expect(attachedContextLogic().values.sentContextKeysByTask).toEqual({
                'new-task': source === 'both' ? ['insight:scene-sig', 'insight:sig'] : ['insight:sig'],
            })
            expect(attachedContextLogic().values.chatChipsByTask['new-task'].map((chip) => chip.id)).toEqual(
                source === 'both' ? ['insight:scene-sig', 'insight:sig', 'text:Text'] : ['insight:sig', 'text:Text']
            )
            expect(logic.values.newTaskData.seedContextItems).toBeUndefined()
            expect(attachedContextLogic().values.contextItems).toHaveLength(
                source === 'seed' ? 0 : source === 'both' ? 1 : 2
            )
        }
    )

    // A pinned surface replaces the page's context, but the user's own pick must still reach the first message.
    it('sends a new chat pick alongside pinned context and clears the draft', async () => {
        const pinned = taskTrackerSceneLogic({
            panelId: 'pinned-context',
            contextItems: [{ type: 'insight', key: 'pinned', label: 'Pinned' }],
        })
        pinned.mount()
        attachedContextLogic().actions.registerContext('scene', [{ type: 'insight', key: 'page', label: 'Page' }])
        attachedContextLogic().actions.pickItem({ type: 'dashboard', key: 7, label: 'Weekly' })

        pinned.actions.setNewTaskData({ description: 'why the drop?' })
        pinned.actions.submitNewTask()
        await expectLogic(pinned).toFinishAllListeners()

        expect(runBody?.pending_user_message).toContain('- insight pinned ("Pinned")')
        expect(runBody?.pending_user_message).toContain('- dashboard 7 ("Weekly")')
        expect(runBody?.pending_user_message).not.toContain('- insight page')
        expect(attachedContextLogic().values.pickedByChat['']).toEqual([])
        pinned.unmount()
    })

    // The tasks backend has no server-side consent check (unlike the conversations coordinator), so a
    // send must be blocked client-side before it ever reaches `api.tasks.create` — otherwise a sandbox
    // run starts with zero consent enforcement. Warming is held to the same rule: it boots a cloud
    // sandbox and clones the selected repository, so typing must not start one either. Uses a distinct
    // `panelId` key so the logic is built (and connects to `aiConsentLogic`) after the selector is stubbed.
    it('blocks submitNewTask and warming when AI data processing consent is not accepted', async () => {
        const consent = aiConsentLogic()
        consent.mount()
        jest.spyOn(consent.selectors, 'dataProcessingAccepted').mockReturnValue(false)

        const blockedLogic = taskTrackerSceneLogic({ panelId: 'consent-test' })
        blockedLogic.mount()

        await expectLogic(blockedLogic, () => {
            blockedLogic.actions.setComposerFocused(true)
            blockedLogic.actions.setNewTaskData({ description: 'do the thing' })
            blockedLogic.actions.submitNewTask()
        })
            .toNotHaveDispatchedActions(['noteDraft'])
            .toFinishAllListeners()

        expect(createBody).toBeNull()
        expect(blockedLogic.values.consentBlocked).toBe(true)
        expect(blockedLogic.values.isSubmittingTask).toBe(false)

        blockedLogic.unmount()
        consent.unmount()
        jest.restoreAllMocks()
    })
    // An untouched selection pins nothing: the server resolves the stored team/user default
    // (or its own fallback), so the run can never freeze a client-side guess — a failed or
    // in-flight defaults fetch used to pin the built-in model over the configured default.
    // An explicit pick still sends the full selection.
    it.each([
        {
            description: 'omits the runtime selection when nothing is picked and a default exists',
            resolved: {
                runtime_adapter: 'claude',
                model: 'claude-sonnet-4-6',
                reasoning_effort: 'high',
                source: 'team',
            },
            pick: null,
        },
        {
            description: 'omits the runtime selection when nothing is picked and no default exists',
            resolved: null,
            pick: null,
        },
    ])('$description', async ({ resolved, pick }) => {
        useMocks({ get: { '/api/projects/:team/tasks/@me/config/': myConfigResponse(resolved) } })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.setNewTaskData({ description: 'do the thing', ...(pick ? { model: pick } : {}) })
        logic.actions.submitNewTask()
        await expectLogic(logic).toFinishAllListeners()

        expect(runBody?.model).toBeUndefined()
        expect(runBody?.runtime_adapter).toBeUndefined()
        // The launch mode is still the composer's to state; the server clamps it to whichever
        // runtime the default resolves to.
        expect(runBody?.initial_permission_mode).not.toBeUndefined()
    })

    it('sends the full selection for an explicit pick even when a server default exists', async () => {
        useMocks({
            get: {
                '/api/projects/:team/tasks/@me/config/': myConfigResponse({
                    runtime_adapter: 'claude',
                    model: 'claude-sonnet-4-6',
                    reasoning_effort: 'high',
                    source: 'team',
                }),
            },
        })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.setNewTaskData({ description: 'do the thing', model: 'claude-opus-4-8' })
        logic.actions.submitNewTask()
        await expectLogic(logic).toFinishAllListeners()

        expect(runBody?.model).toEqual('claude-opus-4-8')
        expect(runBody?.runtime_adapter).toEqual('claude')
        expect(runBody?.initial_permission_mode).not.toBeUndefined()
        // The one-off pick resets after submit, back to "use default".
        expect(logic.values.newTaskData.model).toBeNull()
    })

    it('bills a codex default to the saved chatgpt plan when the task submits before the defaults load', async () => {
        const flag = FEATURE_FLAGS.PHAI_SANDBOX_MODE
        featureFlagLogic.actions.setFeatureFlags([flag], { [flag]: true })
        useMocks({
            get: {
                '/api/projects/:team/tasks/@me/config/': myConfigResponse({
                    runtime_adapter: 'codex',
                    model: 'gpt-5',
                    reasoning_effort: 'high',
                    source: 'user',
                }),
                '/api/users/@me/integrations/codex/': { status: 'connected' },
            },
        })
        const billing = codexBillingLogic()
        billing.mount()
        billing.actions.setPreferredCodexModelAccess(ModelAccessEnumApi.OwnSubscription)
        logic.mount()

        logic.actions.setNewTaskData({ description: 'do the thing' })
        logic.actions.submitNewTask()
        await expectLogic(logic).toFinishAllListeners()

        expect(runBody).toMatchObject({
            runtime_adapter: 'codex',
            model: 'gpt-5',
            codex_model_access: ModelAccessEnumApi.OwnSubscription,
        })
        billing.unmount()
    })

    // The repo picker only renders once `repositoryConfig.integrationId` is set (auto-selected from the
    // connected GitHub org). Submitting resets the form, wiping that id; without re-deriving it the picker
    // stays blank for every subsequent new task. Guards that the auto-select is restored after a submit.
    it('restores the repository integration after a submit so the picker reappears', async () => {
        useMocks({
            get: {
                '/api/projects/:team/integrations/': {
                    results: [{ id: 7, kind: 'github', display_name: 'acme/widgets', config: {} }],
                },
            },
        })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        // Auto-selected on mount once the integration list loads — the picker is showing.
        expect(logic.values.newTaskData.repositoryConfig.integrationId).toBe(7)

        logic.actions.setNewTaskData({ description: 'ship it' })
        logic.actions.submitNewTask()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.newTaskData.repositoryConfig.integrationId).toBe(7)
    })

    // A channel host starts on its own repo instead of the remembered one, files the task in its channel, and
    // keeps the shared last-used repo intact.
    it('creates the task in the host channel from the host repository default', async () => {
        let finishCreation!: (response: [number, Record<string, unknown>]) => void
        const creation = new Promise<[number, Record<string, unknown>]>((resolve) => {
            finishCreation = resolve
        })
        useMocks({
            post: {
                '/api/projects/:team/tasks/': async ({ request }) => {
                    createBody = (await request.json()) as Record<string, any>
                    return creation
                },
            },
            get: {
                '/api/projects/:team/integrations/': {
                    results: [{ id: 7, kind: 'github', display_name: 'acme', config: {} }],
                },
            },
        })
        localStorage.setItem(
            'posthog_ai.tasks.lastRepositoryConfig',
            JSON.stringify({ integrationId: 7, repository: 'acme/remembered' })
        )
        const onTaskCreated = jest.fn()
        logic = taskTrackerSceneLogic({
            panelId: 'space-1',
            channelId: 'channel-1',
            initialRepositoryConfig: { integrationId: 7, repository: 'acme/space-repo' },
            onTaskCreated,
        })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.newTaskData.repositoryConfig).toEqual({ integrationId: 7, repository: 'acme/space-repo' })

        logic.actions.setNewTaskData({ description: 'ship it' })
        logic.actions.submitNewTask()
        const nextOnTaskCreated = jest.fn()
        taskTrackerSceneLogic({ ...logic.props, onTaskCreated: nextOnTaskCreated })
        await expectLogic(logic, () =>
            finishCreation([200, { id: 'new-task', latest_run: { id: 'run-1' } }])
        ).toFinishAllListeners()

        expect(createBody).toMatchObject({
            channel: 'channel-1',
            repository: 'acme/space-repo',
            github_integration: 7,
        })
        expect(onTaskCreated).toHaveBeenCalledWith('new-task')
        expect(nextOnTaskCreated).not.toHaveBeenCalled()
        expect(logic.values.newTaskData.repositoryConfig.repository).toBe('acme/space-repo')
        expect(logic.values.persistedRepositoryConfig).toEqual({ integrationId: 7, repository: 'acme/remembered' })
    })

    it('refreshes the rail’s Recent list when a composer creates a session', async () => {
        useMocks({
            get: {
                '/api/projects/:team/task_channels/': [],
                '/api/projects/:team/task_activity/': { results: [] },
            },
        })
        const rail = todaySpacesLogic()
        rail.mount()
        // Step past the load the rail does on mount, so the assertion below can only match a later one.
        await expectLogic(rail).toDispatchActions(['loadRecentTasksSuccess']).toFinishAllListeners()

        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setNewTaskData({ description: 'ship it' })

        await expectLogic(rail, () => {
            logic.actions.submitNewTask()
        })
            .toFinishAllListeners()
            .toDispatchActions(['loadRecentTasks'])

        rail.unmount()
    })

    // The side panel shares this logic, so a hidden picker can still hold a remembered repo. It must not reach the requests.
    it.each(['global', 'runner'])('keeps a repository hidden by a %s override out of requests', async (scope) => {
        useMocks({
            get: {
                '/api/projects/:team/integrations/': {
                    results: [{ id: 7, kind: 'github', display_name: 'acme/widgets', config: {} }],
                },
            },
        })
        const overrides = composerOverrideLogic()
        overrides.mount()
        overrides.actions.registerComposerOverride('new-workflow', { hideRepositorySelector: scope === 'global' })
        if (scope === 'runner') {
            logic = taskTrackerSceneLogic({ panelId: 'btw', composerOverride: { hideRepositorySelector: true } })
        }
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setNewTaskData({ repositoryConfig: { integrationId: 7, repository: 'acme/widgets' } })

        await expectLogic(logic, () => {
            logic.actions.setNewTaskData({ description: 'draft a welcome sequence' })
        }).toDispatchActions(['noteDraft'])

        logic.actions.submitNewTask()
        await expectLogic(logic).toFinishAllListeners()

        expect(createBody).toMatchObject({ repository: null, github_integration: null })

        overrides.unmount()
    })

    // Warm sandboxes are GitHub-only, and the backend rejects a GitLab integration sent with a GitHub one.
    it('creates a GitLab task cold and gives back a warm sandbox held for GitHub', async () => {
        const warm = taskWarmLogic({ panelId: undefined })
        warm.mount()
        warm.actions.setWarmLease({ key: 'k', taskId: 'warm-task', runId: 'warm-run' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners().clearHistory()

        await expectLogic(logic, () => {
            logic.actions.setNewTaskData({
                repositoryConfig: { integrationId: 7, repositoryIntegrationId: 12, repository: 'acme/platform/api' },
            })
            logic.actions.setNewTaskData({ description: 'fix the flaky job' })
        })
            .toNotHaveDispatchedActions(['noteDraft'])
            .toFinishAllListeners()
        expect(cancelledWarmRuns).toEqual(['warm-run'])

        await expectLogic(logic, () => logic.actions.submitNewTask()).toFinishAllListeners()

        expect(createBody).toMatchObject({ repository: 'acme/platform/api', repository_integration: 12 })
        expect(createBody).not.toHaveProperty('github_integration')
        expect(createBody).not.toHaveProperty('branch')
        expect(runBody).toMatchObject({ branch: null })
        expect(logic.values.persistedRepositoryConfig).toEqual({})
        warm.unmount()
    })

    it('keeps runner composer settings independent of scene overrides', () => {
        const overrides = composerOverrideLogic()
        const headlines = welcomeOverrideLogic()
        overrides.mount()
        headlines.mount()
        overrides.actions.registerComposerOverride('scene', { placeholder: 'Edit this notebook' })
        headlines.actions.registerHeadlines('scene', ['Make changes'])
        logic.mount()
        const panel = taskTrackerSceneLogic({
            panelId: 'btw',
            composerOverride: { placeholder: 'Ask a side question...', hideRepositorySelector: true },
            welcomeHeadlines: ['What would you like to know?'],
        })
        panel.mount()

        expect(panel.values.effectiveComposerOverride).toEqual({
            placeholder: 'Ask a side question...',
            hideRepositorySelector: true,
        })
        expect(panel.values.displayHeadline).toBe('What would you like to know?')
        expect(logic.values.effectiveComposerOverride).toEqual({ placeholder: 'Edit this notebook' })
        expect(logic.values.displayHeadline).toBe('Make changes')

        panel.unmount()
        expect(logic.values.effectiveComposerOverride).toEqual({ placeholder: 'Edit this notebook' })
        headlines.unmount()
        overrides.unmount()
    })

    // An embedded instance (e.g. Max's side panel runner) keeps the run in place instead of navigating the
    // host to `/tasks/:id`, and must never have its `activeCreation` cleared by unrelated main-app
    // navigation. Guards against either guard (`props.panelId` in `submitNewTask` / `urlToAction`) being
    // dropped, which would yank the host to the tasks scene or silently drop the panel's in-flight run.
    it.each(['/tasks/some-other-task', '/activity/events'])(
        'keeps an embedded creation in place after navigation to %s',
        async (destination) => {
            const panelLogic = taskTrackerSceneLogic({ panelId: 'test-panel' })
            panelLogic.mount()
            const initialPath = router.values.location.pathname

            panelLogic.actions.setNewTaskData({ description: 'do the thing' })
            panelLogic.actions.submitNewTask()
            await expectLogic(panelLogic).toFinishAllListeners()

            expect(router.values.location.pathname).toBe(initialPath)
            expect(panelLogic.values.activeCreation).toMatchObject({ taskId: 'new-task' })

            router.actions.push(destination)
            expect(panelLogic.values.activeCreation).toMatchObject({ taskId: 'new-task' })

            panelLogic.unmount()
        }
    )

    // Opening a task from the panel's history must render its run in place (a task with a run) or fall
    // back to the full detail page (a task that never ran) — never the other way round.
    it.each([
        {
            description: 'a task with a latest run',
            task: buildTask({
                id: 'task-with-run',
                latest_run: {
                    id: 'run-1',
                    task: 'task-with-run',
                    stage: null,
                    branch: null,
                    status: TaskRunStatus.COMPLETED,
                    environment: TaskRunEnvironment.CLOUD,
                    runtime_adapter: null,
                    model: null,
                    reasoning_effort: null,
                    log_url: null,
                    error_message: null,
                    output: null,
                    task_summary: null,
                    task_tags: [],
                    state: {},
                    artifacts: [],
                    created_at: '2026-01-01T00:00:00Z',
                    updated_at: '2026-01-01T00:00:00Z',
                    completed_at: '2026-01-01T00:00:00Z',
                },
            }),
            expectedActiveCreation: { streamKey: 'run-1', taskId: 'task-with-run', runId: 'run-1' },
            expectedPath: undefined,
        },
        {
            description: 'a task that never ran',
            task: buildTask({ id: 'task-without-run', latest_run: null }),
            expectedActiveCreation: null,
            expectedPath: '/tasks/task-without-run',
        },
    ])('openExistingTask opens $description', ({ task, expectedActiveCreation, expectedPath }) => {
        logic.mount()
        const initialPath = router.values.location.pathname
        // Set beforehand to prove opening a task resets it, even for the never-ran/navigate case.
        logic.actions.toggleHistory()
        expect(logic.values.historyExpanded).toBe(true)

        logic.actions.openExistingTask(task)

        expect(logic.values.activeCreation).toEqual(expectedActiveCreation)
        expect(logic.values.historyExpanded).toBe(false)
        expect(router.values.location.pathname).toContain(expectedPath ?? initialPath)
    })

    it('acknowledges a stored handoff only after the task composer mounts', async () => {
        router.actions.push(urls.ai())
        sessionStorage.setItem(
            AI_PROMPT_HANDOFF_KEY,
            JSON.stringify({
                id: 'stored-demo-request',
                createdAt: Date.now(),
                projectId: 997,
                userId: getCurrentUserIdOrNone(),
                prompt: 'Explain demo retention',
                autoSubmit: false,
            })
        )
        const unmountBridge = phaiAiComposerSeedLogic().mount()
        try {
            expect(sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY)).not.toBeNull()
            logic.mount()
            expect(logic.values.newTaskData.description).toBe('Explain demo retention')
            expect(sessionStorage.getItem(AI_PROMPT_HANDOFF_KEY)).toBeNull()
        } finally {
            unmountBridge()
        }
    })

    it('keeps the new scene handoff active when another task is open', async () => {
        router.actions.push(urls.ai(), { task: 'previous-task' })
        logic.mount()
        sidePanelStateLogic.mount()
        const unmountBridge = phaiAiComposerSeedLogic().mount()
        try {
            await openAiPrompt('Analyze demo retention', { target: 'scene' })
            await expectLogic(logic).toFinishAllListeners()

            expect(createBody).toMatchObject({ description: 'Analyze demo retention' })
            expect(logic.values.activeCreation).toMatchObject({ taskId: 'new-task' })
            expect(router.values.searchParams).toEqual({ task: 'new-task' })
        } finally {
            unmountBridge()
            sidePanelStateLogic.unmount()
        }
    })

    it.each([null, '/activity/events'])('keeps a URL prompt attached until navigation to %s', async (destination) => {
        let finishCreation!: (response: [number, Record<string, unknown>]) => void
        const creation = new Promise<[number, Record<string, unknown>]>((resolve) => {
            finishCreation = resolve
        })
        let createCount = 0
        let warmCount = 0
        useMocks({
            post: {
                '/api/projects/:team/tasks/': async ({ request }) => {
                    createCount++
                    createBody = (await request.json()) as Record<string, unknown>
                    return creation
                },
                '/api/projects/:team/tasks/warm/': () => {
                    warmCount++
                    return [200, { task_id: 'unused-task', run_id: 'unused-run' }]
                },
            },
        })
        jest.useFakeTimers()
        router.actions.push(urls.ai(undefined, 'analyze churn'))
        const unmountBridge = phaiAiComposerSeedLogic().mount()
        try {
            logic.mount()
            expect(logic.values.activeCreation).toBeNull()
            expect(logic.values.newTaskData.description).toBe('analyze churn')
            logic.actions.submitNewTask()
            const streamKey = logic.values.activeCreation!.streamKey
            expect(runStreamLogic({ streamKey }).values.threadItems).toEqual([
                expect.objectContaining({ type: 'human_message', text: 'analyze churn' }),
            ])
            await jest.advanceTimersByTimeAsync(300)
            jest.useRealTimers()
            expect(warmCount).toBe(0)
            if (destination) {
                router.actions.push(destination)
                expect(logic.values.activeCreation).toBeNull()
            }
            await expectLogic(logic, () =>
                finishCreation([200, { id: 'new-task', latest_run: { id: 'run-1' } }])
            ).toFinishAllListeners()

            expect(createBody).toMatchObject({ description: 'analyze churn' })
            expect(createCount).toBe(1)
            if (destination) {
                expect(logic.values.activeCreation).toBeNull()
                expect(router.values.location.pathname).toContain(destination)
            } else {
                expect(logic.values.activeCreation).toMatchObject({ taskId: 'new-task', runId: 'run-1' })
                expect(router.values.location.pathname).toBe('/project/997/ai')
                expect(router.values.searchParams).toEqual({ task: 'new-task' })
            }
        } finally {
            jest.useRealTimers()
            finishCreation([200, { id: 'new-task', latest_run: { id: 'run-1' } }])
            unmountBridge()
        }
    })

    // A CTA opens the panel and stamps its prompt onto composerSeedLogic BEFORE the composer mounts, so the
    // seed must be picked up on mount — this is the live breakage the seam fixes (the prompt was dropped).
    // autoSubmit=false must only prefill, never send. Guards the afterMount pickup, the consume-once clear,
    // and that a non-auto seed doesn't submit.
    it('picks up a seed set before mount and prefills without submitting when autoSubmit is false', async () => {
        const seedLogic = composerSeedLogic()
        seedLogic.mount()
        const contextItems = [{ type: 'skill', key: 'example-skill' }]
        const files = [new File(['demo'], 'notes.txt', { type: 'text/plain' })]
        seedLogic.actions.setSeed({ prompt: 'analyze churn', autoSubmit: false, contextItems, files })

        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.stagedAttachments.map(({ file }) => file)).toEqual(files)
        logic.actions.applyComposerSeed()
        expect(logic.values.stagedAttachments).toHaveLength(1)
        expect(logic.values.newTaskData.description).toBe('analyze churn')
        expect(logic.values.newTaskData.seedContextItems).toEqual(contextItems)
        expect(seedLogic.values.seed).toBeNull()
        // No submit: submitting opens an optimistic activeCreation, prefill-only leaves it null.
        expect(logic.values.activeCreation).toBeNull()

        seedLogic.actions.setSeed({ prompt: 'unrelated request', autoSubmit: false })
        expect(logic.values.newTaskData.seedContextItems).toBeUndefined()

        seedLogic.actions.setSeed({ prompt: 'analyze churn', autoSubmit: false, contextItems })
        logic.actions.setNewTaskData({ description: 'different request' })
        expect(logic.values.newTaskData.seedContextItems).toBeUndefined()

        seedLogic.actions.setSeed({ prompt: 'analyze churn', autoSubmit: false, contextItems })
        logic.actions.setNewTaskData({ description: 'analyze churn' })
        expect(logic.values.newTaskData.seedContextItems).toEqual(contextItems)
        logic.unmount()
        logic.mount()
        expect(logic.values.newTaskData.seedContextItems).toBeUndefined()

        seedLogic.unmount()
    })

    // A seed arriving while the composer is already mounted (the panel was open when another CTA fired) must
    // apply immediately via the setSeed listener, and autoSubmit=true must send it. Re-applying afterwards must
    // not re-submit — a reopened panel must never resend a stale prompt. Guards the listener path, the
    // auto-submit wiring, and consume-once.
    it.each([false, true])(
        'applies a seed once to an empty composer (requireEmptyComposer=%s)',
        async (requireEmptyComposer) => {
            let createCount = 0
            useMocks({
                post: {
                    '/api/projects/:team/tasks/': async ({ request }) => {
                        createCount++
                        createBody = (await request.json()) as Record<string, any>
                        return [200, { id: 'new-task', ...createBody }]
                    },
                    '/api/projects/:team/tasks/:id/run/': () => [200, { id: 'new-task', latest_run: { id: 'run-1' } }],
                },
            })

            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            composerSeedLogic().actions.setSeed({
                prompt: 'summarize experiment',
                autoSubmit: true,
                model: 'claude-opus-5-5',
                requireEmptyComposer,
            })
            await expectLogic(logic).toFinishAllListeners()

            expect(createBody).toMatchObject({
                description: 'summarize experiment',
                repository: null,
                model: 'claude-opus-5-5',
                runtime_adapter: 'claude',
            })
            expect(logic.values.activeCreation).toMatchObject({ taskId: 'new-task' })
            expect(composerSeedLogic().values.seed).toBeNull()
            expect(createCount).toBe(1)

            // Consumed seed is inert: re-triggering must not create a second task.
            logic.actions.applyComposerSeed()
            await expectLogic(logic).toFinishAllListeners()
            expect(createCount).toBe(1)
        }
    )

    it.each(['text', 'file'] as const)(
        'leaves an existing %s draft untouched by an isolated handoff',
        async (draft) => {
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            const file = new File(['invented sample'], 'example.csv', { type: 'text/csv' })
            if (draft === 'text') {
                logic.actions.setNewTaskData({ description: 'Unsent question' })
            } else {
                logic.actions.addFiles([file])
            }
            composerSeedLogic().actions.setSeed({
                prompt: 'Build a notebook app',
                autoSubmit: true,
                requireEmptyComposer: true,
                handoffRequestId: 'notebook-request',
            })
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.activeCreation).toBeNull()
            expect(logic.values.newTaskData.description).toBe(draft === 'text' ? 'Unsent question' : '')
            expect(logic.values.stagedAttachments.map(({ file }) => file)).toEqual(draft === 'file' ? [file] : [])
            expect(composerSeedLogic().values.seed).toBeNull()
        }
    )

    // A seed arriving while a submit is in flight must not start a second concurrent create/run (the two
    // requests would fight over the composer and activeCreation) and must not be lost: it stays pending and
    // applies once the submission resolves — auto-submitting then, or surviving the post-submit form reset
    // as a prefill. Guards the isSubmittingTask hold in applyComposerSeed and the reset-before-success order.
    it.each([
        { autoSubmit: true, expectedCreates: 2 },
        { autoSubmit: false, expectedCreates: 1 },
    ])(
        'holds a seed arriving mid-submit and applies it after the submission resolves (autoSubmit=$autoSubmit)',
        async ({ autoSubmit, expectedCreates }) => {
            let createCount = 0
            useMocks({
                post: {
                    '/api/projects/:team/tasks/': async ({ request }) => {
                        createCount++
                        createBody = (await request.json()) as Record<string, any>
                        return [200, { id: `task-${createCount}`, ...createBody }]
                    },
                    '/api/projects/:team/tasks/:id/run/': () => [200, { id: 'run-1' }],
                },
            })
            logic.mount()

            composerSeedLogic().actions.setSeed({ prompt: 'first', autoSubmit: true })
            // The first submit is now in flight; a second CTA fires before it resolves.
            composerSeedLogic().actions.setSeed({ prompt: 'second', autoSubmit })
            // Held, not applied: the seed is still pending and no second submission started.
            expect(composerSeedLogic().values.seed).toMatchObject({ prompt: 'second' })

            await expectLogic(logic).toFinishAllListeners()

            expect(createCount).toBe(expectedCreates)
            expect(composerSeedLogic().values.seed).toBeNull()
            if (autoSubmit) {
                expect(createBody).toMatchObject({ description: 'second' })
            } else {
                expect(logic.values.newTaskData.description).toBe('second')
            }
        }
    )
})
