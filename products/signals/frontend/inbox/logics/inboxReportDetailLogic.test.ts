import { MOCK_DEFAULT_PROJECT, MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { waitFor } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { lemonToast } from '@posthog/lemon-ui'

import { ApiConfig } from 'lib/api'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { REPORT_AI_PANEL } from '~/layout/ai/aiPanelIds'
import { runnerPanelLogic } from '~/layout/ai/runnerPanelLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { useMocks } from '~/mocks/jest'
import type { MockResolverInfo } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'
import { SidePanelTab } from '~/types'

import { TaskRunStatus } from 'products/posthog_ai/frontend/types/taskTypes'
import type {
    ReportDecisionSetByApi,
    ReportRepositoryDecisionApi,
    SignalReportCheckApi,
} from 'products/signals/frontend/generated/api.schemas'

import { ReportTaskPurpose } from '../components/detail/artefactTypes'
import { INBOX_EVENTS } from '../inboxAnalytics'
import { inboxSceneLogic } from '../inboxSceneLogic'
import { REPORT_AI_PANEL_ID, inboxTaskKickoffLogic } from '../inboxTaskKickoffLogic'
import { EnrichedReviewer, SignalReport, SignalReportStatus } from '../types'
import { inboxBulkActionsLogic } from './inboxBulkActionsLogic'
import { ReportTaskEntry, implementationSlotClaim, inboxReportDetailLogic } from './inboxReportDetailLogic'
import { reportSpendLogic } from './reportSpendLogic'

const REPORT = { id: 'report-1', status: 'ready', title: 'Checkout errors spiked' } as unknown as SignalReport

const linkedTask = (purpose: ReportTaskPurpose, status: TaskRunStatus | null, prUrl?: string): ReportTaskEntry =>
    ({
        task: { latest_run: status ? { status, output: prUrl ? { pr_url: prUrl } : undefined } : null },
        purpose,
        purposeLabel: purpose,
        startedAt: '2026-01-01T00:00:00Z',
    }) as unknown as ReportTaskEntry

describe('inboxReportDetailLogic', () => {
    it.each([
        { purpose: 'research', slowUsage: false },
        { purpose: 'implementation', slowUsage: false },
        { purpose: 'implementation', slowUsage: true },
    ])(
        'loads usage once and refreshes while $purpose runs and settles (slow usage: $slowUsage)',
        async ({ purpose, slowUsage }) => {
            jest.useFakeTimers({
                doNotFake: [
                    'Date',
                    'performance',
                    'queueMicrotask',
                    'setTimeout',
                    'clearTimeout',
                    'setImmediate',
                    'clearImmediate',
                    'nextTick',
                ],
            })
            let status = TaskRunStatus.IN_PROGRESS
            let amount = 125
            let releaseSignals!: () => void
            const pendingSignals = new Promise<void>((resolve) => {
                releaseSignals = resolve
            })
            let pendingUsage: Promise<void> | undefined
            let releaseUsage: (() => void) | undefined
            let notifyUsageStarted = (): void => {}
            const usageRequest = jest.fn(async () => {
                const requestedAmount = amount
                notifyUsageStarted()
                await pendingUsage
                return {
                    generation: { total_spend: purpose === 'research' ? requestedAmount : 0, incomplete: false },
                    implementation: {
                        total_spend: purpose === 'implementation' ? requestedAmount : null,
                        incomplete: false,
                    },
                    shared_scout_runs: { total_spend: null, incomplete: false },
                    scout_authored: false,
                }
            })
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': {
                        results: [
                            {
                                id: 'task-run',
                                type: 'task_run',
                                content: { task_id: 'active-task', product: 'signals', type: purpose },
                                created_at: '2026-01-01T00:00:00Z',
                            },
                        ],
                    },
                    '/api/projects/:team_id/tasks/:id/': () => ({
                        id: 'active-task',
                        latest_run: { id: 'active-run', status },
                    }),
                    '/api/projects/:team_id/signals/reports/:id/checks/': { results: [] },
                    '/api/projects/:team_id/signals/reports/:id/signals/': async () => {
                        await pendingSignals
                        return { signals: [] }
                    },
                    '/api/projects/:team_id/signals/reports/:id/spend/': usageRequest,
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                },
            })
            initKeaTests()
            const usage = reportSpendLogic({ teamId: MOCK_DEFAULT_TEAM.id, reportId: REPORT.id })
            const logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            usage.mount()
            logic.mount()
            try {
                await expectLogic(usage).toDispatchActions(['loadSpendSuccess'])
                expect(usageRequest).toHaveBeenCalledTimes(1)
                releaseSignals()
                await expectLogic(logic).toDispatchActions(['loadReportSignalsSuccess']).toFinishAllListeners()
                await expectLogic(usage).toFinishAllListeners()
                expect(usageRequest).toHaveBeenCalledTimes(1)

                expect(logic.values.shouldPollReportTasks).toBe(true)
                amount = 250
                let usageStarted: Promise<void> | undefined
                if (slowUsage) {
                    usageStarted = new Promise<void>((resolve) => {
                        notifyUsageStarted = resolve
                    })
                    pendingUsage = new Promise<void>((resolve) => {
                        releaseUsage = resolve
                    })
                }
                await expectLogic(logic, () => jest.advanceTimersByTime(5000)).toDispatchActions([
                    'loadReportArtefacts',
                    'loadReportTasksSuccess',
                ])
                if (slowUsage) {
                    await usageStarted
                    for (let poll = 0; poll < 2; poll++) {
                        await expectLogic(logic, () => jest.advanceTimersByTime(5000)).toDispatchActions([
                            'loadReportArtefacts',
                            'loadReportTasksSuccess',
                        ])
                    }
                    expect(usage.values.spendLoading).toBe(true)
                } else {
                    await expectLogic(usage).toFinishAllListeners()
                }
                expect(usageRequest).toHaveBeenCalledTimes(2)
                expect(usage.values.spend?.[purpose === 'research' ? 'generation' : 'implementation'].total_spend).toBe(
                    slowUsage ? 125 : 250
                )

                status = TaskRunStatus.COMPLETED
                amount = 375
                await expectLogic(logic, () => jest.advanceTimersByTime(5000)).toDispatchActions([
                    'loadReportArtefacts',
                    'loadReportTasksSuccess',
                ])
                if (slowUsage) {
                    expect(usageRequest).toHaveBeenCalledTimes(2)
                    pendingUsage = undefined
                    releaseUsage?.()
                }
                await expectLogic(usage).toFinishAllListeners()
                expect(usageRequest).toHaveBeenCalledTimes(3)
                expect(usage.values.spend?.[purpose === 'research' ? 'generation' : 'implementation'].total_spend).toBe(
                    375
                )
                expect(logic.values.shouldPollReportTasks).toBe(false)
                jest.advanceTimersByTime(10000)
                await expectLogic(logic).toFinishAllListeners()
                expect(usageRequest).toHaveBeenCalledTimes(3)
            } finally {
                releaseSignals()
                releaseUsage?.()
                logic.unmount()
                usage.unmount()
                jest.useRealTimers()
            }
        }
    )

    it.each([SignalReportStatus.READY, SignalReportStatus.MONITORING])(
        'orders report runs and refreshes settled tasks appropriately in %s',
        async (status) => {
            let latestRunId: string | null = null
            let taskLatestRunId = 'old-run'
            let now = Date.now()
            const clock = jest.spyOn(Date, 'now').mockImplementation(() => now)
            const taskRequests: string[] = []
            const runs = [
                { taskId: 'implementation-old', type: 'implementation', startedAt: '2026-01-01T01:00:00Z' },
                { taskId: 'research', type: 'research', startedAt: '2026-01-01T02:00:00Z' },
                { taskId: 'implementation-new', type: 'implementation', startedAt: '2026-01-01T03:00:00Z' },
                { taskId: 'scout', type: 'scout', startedAt: '2026-01-01T04:00:00Z' },
                { taskId: 'implementation-old', type: 'implementation', startedAt: '2026-01-01T05:00:00Z' },
            ]
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': () => ({
                        results: runs.map(({ taskId, type, startedAt }, index) => ({
                            id: `task-run-${index}`,
                            type: 'task_run',
                            content: {
                                task_id: taskId,
                                product: 'signals',
                                type,
                                run_id: taskId === runs[0].taskId ? latestRunId : null,
                            },
                            created_at: startedAt,
                        })),
                    }),
                    '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                    '/api/projects/:team_id/signals/reports/:id/checks/': { results: [] },
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                    '/api/projects/:team_id/tasks/:id/': (req) => {
                        taskRequests.push(String(req.params.id))
                        return [
                            200,
                            {
                                id: req.params.id,
                                latest_run: {
                                    id: req.params.id === runs[0].taskId ? taskLatestRunId : 'old-run',
                                    status: TaskRunStatus.COMPLETED,
                                },
                            },
                        ]
                    },
                },
            })
            initKeaTests()
            const logic = inboxReportDetailLogic({ reportId: REPORT.id, report: { ...REPORT, status } })
            logic.mount()
            try {
                await expectLogic(logic).toFinishAllListeners()
                expect(logic.values.reportTasks?.map((entry) => entry.task.id)).toEqual([
                    'scout',
                    'implementation-new',
                    'research',
                    'implementation-old',
                ])
                expect(taskRequests).toHaveLength(4)
                logic.actions.loadReportArtefacts()
                await expectLogic(logic).toFinishAllListeners()
                expect(taskRequests).toHaveLength(status === SignalReportStatus.MONITORING ? 4 : 8)
                const beforeNewRun = taskRequests.length
                latestRunId = 'replacement-run'
                taskLatestRunId = latestRunId
                logic.actions.loadReportArtefacts()
                await expectLogic(logic).toFinishAllListeners()
                expect(taskRequests).toHaveLength(beforeNewRun + (status === SignalReportStatus.MONITORING ? 1 : 4))
                taskLatestRunId = 'run-without-artefact'
                now += 60_000
                logic.actions.loadReportArtefacts()
                await expectLogic(logic).toFinishAllListeners()
                expect(
                    logic.values.reportTasks?.find((entry) => entry.task.id === runs[0].taskId)?.task.latest_run?.id
                ).toBe(taskLatestRunId)
                const afterRefresh = taskRequests.length
                logic.actions.loadReportArtefacts()
                await expectLogic(logic).toFinishAllListeners()
                expect(taskRequests).toHaveLength(afterRefresh + (status === SignalReportStatus.MONITORING ? 0 : 4))
            } finally {
                clock.mockRestore()
                logic.unmount()
            }
        }
    )

    describe('report editing', () => {
        let logic: ReturnType<typeof inboxReportDetailLogic.build>

        beforeEach(async () => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': { results: [] },
                    '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                    '/api/projects/:team_id/signals/reports/:id/checks/': { results: [] },
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                },
            })
            initKeaTests()
            logic = inboxReportDetailLogic({ reportId: REPORT.id, report: { ...REPORT, priority: 'P1' } })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
        })

        afterEach(() => {
            if (logic.isMounted()) {
                logic.unmount()
            }
        })

        it('refreshes the inbox after a successful save when the detail has unmounted', async () => {
            const bulkLogic = inboxBulkActionsLogic()
            bulkLogic.mount()
            const refresh = jest.spyOn(bulkLogic.actions, 'reportStateChanged')
            const errorToast = jest.spyOn(lemonToast, 'error')
            let completeSave: () => void = () => {}
            const pendingSave = new Promise<void>((resolve) => {
                completeSave = resolve
            })
            const save = jest.fn(async () => {
                await pendingSave
                return [200, { ...REPORT, priority: 'P2' }]
            })
            useMocks({ put: { '/api/projects/:team_id/signals/reports/:id/priority/': save } })
            try {
                logic.actions.updatePriority('P2')
                await waitFor(() => expect(save).toHaveBeenCalledTimes(1))
                logic.unmount()
                completeSave()
                await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1))
                expect(errorToast).not.toHaveBeenCalled()
            } finally {
                refresh.mockRestore()
                errorToast.mockRestore()
                bulkLogic.unmount()
            }
        })

        it('preserves drafts and expanded runs on priority saves and refreshed props, but clears them for another report', async () => {
            const draft = { path: 'src/example.ts', line: 12, side: 'RIGHT' as const }
            logic.actions.openDraftThread(draft)
            logic.actions.setEditingCommentId('comment-1')
            logic.actions.toggleExpandedTask('task-1')
            useMocks({ put: { '/api/projects/:team_id/signals/reports/:id/priority/': { ...REPORT, priority: 'P2' } } })
            logic.actions.updatePriority('P2')
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.draftThread).toEqual(draft)
            expect(logic.values.editingCommentId).toBe('comment-1')
            expect(logic.values.expandedTaskIds).toEqual(['task-1'])
            inboxReportDetailLogic({ reportId: REPORT.id, report: { ...REPORT, priority: 'P2' } })
            expect(logic.values.draftThread).toEqual(draft)
            expect(logic.values.editingCommentId).toBe('comment-1')
            expect(logic.values.expandedTaskIds).toEqual(['task-1'])
            logic.actions.setReport({ ...REPORT, id: 'another-report' })
            expect(logic.values.draftThread).toBeNull()
            expect(logic.values.editingCommentId).toBeNull()
            expect(logic.values.expandedTaskIds).toEqual([])
        })

        it('saves the priority, records the change, and ignores another edit while the request is in flight', async () => {
            const capture = jest.spyOn(posthog, 'capture')
            let completeSave: () => void = () => {}
            const pendingSave = new Promise<void>((resolve) => {
                completeSave = resolve
            })
            const save = jest.fn(async () => {
                await pendingSave
                return [200, { ...REPORT, priority: 'P2', updated_at: '2026-10-10T12:00:00Z' }]
            })
            useMocks({ put: { '/api/projects/:team_id/signals/reports/:id/priority/': save } })
            logic.actions.updatePriority('P2')
            await waitFor(() => expect(save).toHaveBeenCalledTimes(1))
            expect(logic.values.prioritySaving).toBe(true)
            expect(logic.values.report?.priority).toBe('P1')
            logic.actions.updatePriority('P0')
            completeSave()
            await expectLogic(logic).toFinishAllListeners()
            expect(save).toHaveBeenCalledTimes(1)
            expect(logic.values.report?.priority).toBe('P2')
            expect(logic.values.prioritySaving).toBe(false)
            logic.actions.updatePriority('P2')
            await expectLogic(logic).toFinishAllListeners()
            expect(save).toHaveBeenCalledTimes(1)
            const decisionEvents = capture.mock.calls.filter(
                ([event]) => event === INBOX_EVENTS.REPORT_DECISION_CHANGED
            )
            expect(decisionEvents).toEqual([
                [
                    INBOX_EVENTS.REPORT_DECISION_CHANGED,
                    expect.objectContaining({
                        decision: 'priority',
                        previous_value: 'P1',
                        new_value: 'P2',
                        surface: 'detail_pane',
                    }),
                    undefined,
                ],
            ])
            capture.mockRestore()
        })

        it('saves the repository and attributes it to the person with the value it replaced', async () => {
            const capture = jest.spyOn(posthog, 'capture')
            const person = { id: 1, uuid: 'person-1', first_name: 'Jane', last_name: 'Doe', email: 'jane@example.com' }
            const decision = (
                value: string,
                setBy: Pick<ReportDecisionSetByApi, 'kind'> & Partial<ReportDecisionSetByApi>,
                setAt: string
            ): ReportRepositoryDecisionApi => ({
                value,
                reason: 'Reason.',
                set_at: setAt,
                set_by: { user: null, agent: null, task_id: null, ...setBy },
            })
            logic.actions.setReport({
                ...REPORT,
                repo_slug: 'example/web',
                decisions: {
                    repository: decision('example/web', { kind: 'task', task_id: 'task-1' }, '2026-10-09T12:00:00Z'),
                    priority: null,
                    actionability: null,
                    already_addressed: null,
                },
            })
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': {
                        results: [
                            {
                                id: 'selection-1',
                                type: 'repo_selection',
                                content: { repository: 'example/web' },
                                created_at: '2026-10-09T12:00:00Z',
                                actor_kind: 'task',
                            },
                            {
                                id: 'selection-2',
                                type: 'repo_selection',
                                content: { repository: 'example/api' },
                                created_at: '2026-10-10T12:00:00Z',
                                actor_kind: 'user',
                            },
                        ],
                    },
                },
                put: {
                    '/api/projects/:team_id/signals/reports/:id/repository/': {
                        ...REPORT,
                        repo_slug: 'example/api',
                        updated_at: '2026-10-10T12:00:00Z',
                        decisions: {
                            repository: decision('example/api', { kind: 'user', user: person }, '2026-10-10T12:00:00Z'),
                            priority: null,
                            actionability: null,
                            already_addressed: null,
                        },
                    },
                },
            })
            logic.actions.updateRepository('example/api')
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.report?.repo_slug).toBe('example/api')
            expect(logic.values.repositorySaving).toBe(false)
            expect(logic.values.decisionAttributions?.repository).toEqual({
                person,
                agent: null,
                setAt: '2026-10-10T12:00:00Z',
                reason: null,
                previousValue: 'example/web',
            })
            expect(capture.mock.calls.filter(([event]) => event === INBOX_EVENTS.REPORT_DECISION_CHANGED)).toEqual([
                [
                    INBOX_EVENTS.REPORT_DECISION_CHANGED,
                    expect.objectContaining({
                        decision: 'repository',
                        previous_value: 'example/web',
                        new_value: 'example/api',
                        previous_set_by: 'agent',
                    }),
                    undefined,
                ],
            ])
            capture.mockRestore()
        })

        it('sends one actionability change and takes the status the change moved the report to', async () => {
            const capture = jest.spyOn(posthog, 'capture')
            const bodies: Record<string, unknown>[] = []
            const save = jest.fn(async ({ request }: MockResolverInfo): Promise<[number, SignalReport]> => {
                const body = (await request.json()) as Record<string, unknown>
                bodies.push(body)
                return [
                    200,
                    {
                        ...REPORT,
                        actionability: 'requires_human_input',
                        already_addressed: body.already_addressed === true,
                        status: SignalReportStatus.PENDING_INPUT,
                        updated_at: '2026-10-10T12:00:00Z',
                    },
                ]
            })
            useMocks({ put: { '/api/projects/:team_id/signals/reports/:id/actionability/': save } })
            logic.actions.setReport({ ...REPORT, actionability: 'immediately_actionable', already_addressed: false })
            logic.actions.updateActionability({ actionability: 'requires_human_input' })
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.report).toMatchObject({
                actionability: 'requires_human_input',
                already_addressed: false,
                status: SignalReportStatus.PENDING_INPUT,
            })
            logic.actions.updateActionability({ alreadyAddressed: true })
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.report?.already_addressed).toBe(true)
            expect(logic.values.actionabilitySaving).toBe(false)
            expect(bodies).toEqual([{ actionability: 'requires_human_input' }, { already_addressed: true }])
            const decisionEvents = capture.mock.calls
                .filter(([event]) => event === INBOX_EVENTS.REPORT_DECISION_CHANGED)
                .map(([, properties]) => properties)
            expect(decisionEvents).toEqual([
                expect.objectContaining({
                    decision: 'actionability',
                    previous_value: 'immediately_actionable',
                    new_value: 'requires_human_input',
                }),
                expect.objectContaining({ decision: 'already_addressed', previous_value: 'false', new_value: 'true' }),
            ])
            capture.mockRestore()
        })

        it.each([200, 500])(
            'guards Monitoring submissions and releases the guard after response %s',
            async (responseStatus) => {
                let completeSave: () => void = () => {}
                const pendingSave = new Promise<void>((resolve) => {
                    completeSave = resolve
                })
                const save = jest.fn(async (request: MockResolverInfo): Promise<[number, SignalReport]> => {
                    expect(request.params.team_id).toBe(String(ApiConfig.getCurrentProjectId()))
                    await pendingSave
                    return [responseStatus, { ...REPORT, status: SignalReportStatus.POTENTIAL }]
                })
                const originalProjectId = ApiConfig.getCurrentProjectId()
                ApiConfig.setCurrentProjectId(456)
                try {
                    useMocks({ post: { '/api/projects/:team_id/signals/reports/:id/state/': save } })
                    logic.actions.changeReportState('potential')
                    await waitFor(() => expect(save).toHaveBeenCalledTimes(1))
                    expect(logic.values.reportStateSaving).toBe(true)
                    logic.actions.changeReportState('potential')
                    completeSave()
                    await expectLogic(logic).toFinishAllListeners()
                    expect(save).toHaveBeenCalledTimes(1)
                    expect(logic.values.reportStateSaving).toBe(false)
                } finally {
                    completeSave()
                    ApiConfig.setCurrentProjectId(originalProjectId)
                }
            }
        )

        // A write that fails without an answer, such as one that timed out, can still have saved on the server.
        it.each<{ write: string; mocks: Parameters<typeof useMocks>[0]; run: () => void }>([
            {
                write: 'claim',
                mocks: { post: { '/api/projects/:team_id/signals/reports/:id/claim/': () => [500, {}] } },
                run: () => logic.actions.setReportClaimed(true),
            },
            {
                write: 'priority',
                mocks: { put: { '/api/projects/:team_id/signals/reports/:id/priority/': () => [500, {}] } },
                run: () => logic.actions.updatePriority('P2'),
            },
            {
                write: 'repository',
                mocks: { put: { '/api/projects/:team_id/signals/reports/:id/repository/': () => [500, {}] } },
                run: () => logic.actions.updateRepository('example/api'),
            },
            {
                write: 'state',
                mocks: { post: { '/api/projects/:team_id/signals/reports/:id/state/': () => [500, {}] } },
                run: () => logic.actions.changeReportState('potential'),
            },
        ])('asks every surface to reload the report after a failed $write write', async ({ mocks, run }) => {
            const bulkLogic = inboxBulkActionsLogic()
            bulkLogic.mount()
            const errorToast = jest.spyOn(lemonToast, 'error')
            try {
                useMocks(mocks)
                await expectLogic(bulkLogic, run).toDispatchActions([
                    bulkLogic.actionCreators.reportWriteFailed([REPORT.id]),
                ])
                expect(errorToast).toHaveBeenCalledTimes(1)
            } finally {
                errorToast.mockRestore()
                bulkLogic.unmount()
            }
        })

        it('keeps the saved priority after a failure and allows retrying', async () => {
            useMocks({ put: { '/api/projects/:team_id/signals/reports/:id/priority/': () => [500, {}] } })
            logic.actions.updatePriority('P2')
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.report?.priority).toBe('P1')
            expect(logic.values.prioritySaving).toBe(false)
            useMocks({ put: { '/api/projects/:team_id/signals/reports/:id/priority/': { ...REPORT, priority: 'P2' } } })
            logic.actions.updatePriority('P2')
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.report?.priority).toBe('P2')
            expect(logic.values.prioritySaving).toBe(false)
        })
    })

    describe('check approval', () => {
        const openCheck = {
            id: 'check-1',
            status: 'pending',
            approved_at: null,
            next_run_at: '2026-10-13T00:00:00Z',
        } as SignalReportCheckApi
        let logic: ReturnType<typeof inboxReportDetailLogic.build>

        beforeEach(async () => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': { results: [] },
                    '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                    '/api/projects/:team_id/signals/reports/:id/checks/': { results: [openCheck] },
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                },
                post: {
                    '/api/projects/:team_id/signals/reports/:id/checks/:check_id/approve/': {
                        ...openCheck,
                        approved_at: '2026-09-30T00:00:00Z',
                    },
                },
            })
            initKeaTests()
            logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
        })

        afterEach(() => logic.unmount())

        it('updates only the approved row and clears its loading state', async () => {
            logic.actions.approveReportCheck(openCheck.id)
            expect(logic.values.approvingCheckIds).toContain(openCheck.id)

            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.approvingCheckIds).toEqual([])
            expect(logic.values.reportChecks?.[0].approved_at).toBe('2026-09-30T00:00:00Z')
            expect(logic.values.reportChecks?.[0].next_run_at).toBe(openCheck.next_run_at)
        })
    })

    describe('claiming a report opened from an out-of-date list row', () => {
        const claimBy = (
            kind: 'task' | 'user' | 'agent',
            claimId: string,
            userUuid?: string
        ): NonNullable<SignalReport['assignee']> =>
            ({
                claim_id: claimId,
                kind,
                user: userUuid ? { id: 1, uuid: userUuid, first_name: 'Ada', email: 'ada@example.com' } : null,
                task_id: kind === 'task' ? 'task-1' : null,
                agent: kind === 'agent' ? 'codex' : null,
                claimed_at: '2026-01-01T00:00:00Z',
                responsible_user: null,
            }) as unknown as NonNullable<SignalReport['assignee']>

        it.each<{
            name: string
            serverAssignee: NonNullable<SignalReport['assignee']>
            expectedBodies: unknown[]
            expectedToast: string | null
            shownAssignee?: SignalReport['assignee']
            takeover?: boolean
            confirmedAssignee?: SignalReport['assignee']
        }>([
            {
                name: 'takes over the task claim the list row did not show',
                serverAssignee: claimBy('task', 'claim-task'),
                expectedBodies: [{ takeover: false }, { takeover: true, takeover_claim_id: 'claim-task' }],
                expectedToast: null,
            },
            {
                name: 'reports a person who claimed the report meanwhile',
                serverAssignee: claimBy('user', 'claim-person', 'other-user'),
                expectedBodies: [{ takeover: false }],
                expectedToast: 'Someone else is already working on this report.',
            },
            {
                name: 'preserves a claim made by a person through their agent meanwhile',
                serverAssignee: claimBy('agent', 'claim-agent', 'other-user'),
                expectedBodies: [{ takeover: false }],
                expectedToast: 'Someone else is already working on this report.',
            },
            {
                name: "takes over a teammate's claim the person confirmed",
                serverAssignee: claimBy('user', 'claim-person', 'other-user'),
                shownAssignee: claimBy('user', 'claim-person', 'other-user'),
                takeover: true,
                expectedBodies: [{ takeover: true, takeover_claim_id: 'claim-person' }],
                expectedToast: null,
            },
            {
                // The report refreshed to a newer claim while the dialog was open, so the takeover must name the
                // claim the dialog showed and let the server refuse it.
                name: 'takes over only the claim the dialog showed',
                serverAssignee: claimBy('user', 'claim-person', 'other-user'),
                shownAssignee: claimBy('user', 'claim-newer', 'third-user'),
                confirmedAssignee: claimBy('user', 'claim-person', 'other-user'),
                takeover: true,
                expectedBodies: [{ takeover: true, takeover_claim_id: 'claim-person' }],
                expectedToast: null,
            },
        ])(
            '$name',
            async ({ serverAssignee, expectedBodies, expectedToast, shownAssignee, takeover, confirmedAssignee }) => {
                const myClaim = claimBy('user', 'claim-mine', 'me')
                const bodies: unknown[] = []
                const claim = jest.fn(async ({ request }: MockResolverInfo): Promise<[number, unknown]> => {
                    const body = (await request.json()) as { takeover?: boolean }
                    bodies.push(body)
                    return body.takeover
                        ? [200, { ...REPORT, assignee: myClaim, updated_at: '2026-01-02T00:00:00Z' }]
                        : [409, { detail: 'This report already has an active claim.' }]
                })
                useMocks({
                    get: {
                        '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                        '/api/projects/:team_id/signals/reports/:id/artefacts/': { results: [] },
                        '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                        '/api/projects/:team_id/signals/reports/:id/checks/': { results: [] },
                        '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                        '/api/projects/:team_id/signals/reports/:id/': { ...REPORT, assignee: serverAssignee },
                    },
                    post: { '/api/projects/:team_id/signals/reports/:id/claim/': claim },
                })
                initKeaTests()
                const errorToast = jest.spyOn(lemonToast, 'error')
                const logic = inboxReportDetailLogic({
                    reportId: REPORT.id,
                    report: { ...REPORT, assignee: shownAssignee },
                })
                logic.mount()
                try {
                    await expectLogic(logic).toFinishAllListeners()
                    logic.actions.setReportClaimed(true, takeover, confirmedAssignee)
                    await waitFor(() => expect(logic.values.claimSaving).toBe(false))

                    expect(bodies).toEqual(expectedBodies)
                    if (expectedToast) {
                        expect(errorToast).toHaveBeenCalledWith(expectedToast)
                    } else {
                        expect(errorToast).not.toHaveBeenCalled()
                        expect(logic.values.report?.assignee).toEqual(myClaim)
                    }
                } finally {
                    errorToast.mockRestore()
                    logic.unmount()
                }
            }
        )
    })

    // A claim from the row menu writes a work-log entry, and a ready report without a running task does not poll
    // its artefacts, so the open report must load them again or the claim is missing from its activity log.
    it.each([
        { name: 'its own report', reportId: REPORT.id, loads: 2 },
        { name: 'another report', reportId: 'report-2', loads: 1 },
    ])('reloads the activity log after a list claim on $name', async ({ reportId, loads }) => {
        let artefactLoads = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                '/api/projects/:team_id/signals/reports/:id/artefacts/': () => {
                    artefactLoads++
                    return [200, { results: [] }]
                },
                '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                '/api/projects/:team_id/signals/reports/:id/checks/': { results: [] },
                '/api/projects/:team_id/signals/reports/available_reviewers/': [],
            },
        })
        initKeaTests()
        const bulkLogic = inboxBulkActionsLogic()
        bulkLogic.mount()
        const logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
        logic.mount()
        try {
            await expectLogic(logic).toFinishAllListeners()
            expect(artefactLoads).toBe(1)

            bulkLogic.actions.reportClaimChanged(reportId, null)
            await expectLogic(logic).toFinishAllListeners()

            expect(artefactLoads).toBe(loads)
        } finally {
            logic.unmount()
            bulkLogic.unmount()
        }
    })

    describe('reviewer updates', () => {
        const reviewer: EnrichedReviewer = {
            github_login: 'example-reviewer',
            github_name: 'Example Reviewer',
            relevant_commits: [],
            user: null,
        }
        const artefact = {
            id: 'reviewers-1',
            type: 'suggested_reviewers',
            content: [reviewer],
            created_at: '2026-01-01T00:00:00Z',
        }
        let logic: ReturnType<typeof inboxReportDetailLogic.build>

        beforeEach(async () => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': { results: [artefact] },
                    '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                },
                put: {
                    '/api/projects/:team_id/signals/reports/:id/reviewers/': { ...artefact, content: [] },
                },
            })
            initKeaTests()
            logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
        })

        afterEach(() => {
            if (logic.isMounted()) {
                logic.unmount()
            }
        })

        it('finishes slow pagination across polls and retains project-scoped activity, task runs, and reviewers', async () => {
            const observation = {
                id: 'observation-1',
                type: 'check_observation',
                content: {},
                created_at: '2026-10-01T00:00:00Z',
            }
            const taskRun = {
                id: 'task-run-1',
                type: 'task_run',
                content: { task_id: 'task-1', product: 'signals', type: 'implementation' },
                created_at: '2026-01-01T00:00:00Z',
            }
            const note = {
                id: 'note-1',
                type: 'note',
                content: { note: 'Earlier activity' },
                created_at: '2026-01-01T00:00:00Z',
            }
            let finishPage: () => void = () => {}
            const pendingPage = new Promise<void>((resolve) => {
                finishPage = resolve
            })
            const requests: string[] = []
            const fetchPage = jest.fn(async ({ request }: { request: Request }) => {
                const url = new URL(request.url)
                requests.push(url.pathname)
                if (url.searchParams.has('offset')) {
                    await pendingPage
                    return { results: [artefact, taskRun, note], next: null }
                }
                return {
                    results: [observation],
                    next: `/api/projects/${MOCK_DEFAULT_PROJECT.id}/signals/reports/report-1/artefacts/?limit=1000&offset=1000`,
                }
            })
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': fetchPage,
                    '/api/projects/:team_id/tasks/:id/': {
                        id: 'task-1',
                        latest_run: { status: TaskRunStatus.COMPLETED },
                    },
                },
            })
            logic.unmount()
            jest.useFakeTimers()
            initKeaTests(true, { ...MOCK_DEFAULT_TEAM, id: 99, project_id: MOCK_DEFAULT_PROJECT.id })
            logic = inboxReportDetailLogic({
                reportId: REPORT.id,
                report: { ...REPORT, status: SignalReportStatus.IN_PROGRESS },
            })
            logic.mount()
            try {
                await waitFor(() => expect(fetchPage).toHaveBeenCalledTimes(2))
                await jest.advanceTimersByTimeAsync(10000)
                expect(fetchPage).toHaveBeenCalledTimes(2)
                expect(logic.values.reportArtefactsLoading).toBe(true)
                expect(requests).toEqual([
                    `/api/projects/${MOCK_DEFAULT_PROJECT.id}/signals/reports/${REPORT.id}/artefacts/`,
                    `/api/projects/${MOCK_DEFAULT_PROJECT.id}/signals/reports/${REPORT.id}/artefacts/`,
                ])
                finishPage()
                await expectLogic(logic).toFinishAllListeners()
                expect(logic.values.reportArtefacts?.map((row) => row.id)).toEqual([
                    'observation-1',
                    'reviewers-1',
                    'task-run-1',
                    'note-1',
                ])
                expect(logic.values.reportReviewers).toEqual([reviewer])
                expect(logic.values.reportTasks?.map((entry) => entry.task.id)).toEqual(['task-1'])
                expect(logic.values.reportArtefactsLoading).toBe(false)
                await jest.advanceTimersByTimeAsync(5000)
                await expectLogic(logic).toFinishAllListeners()
                expect(fetchPage).toHaveBeenCalledTimes(4)
            } finally {
                finishPage()
                logic.unmount()
                jest.useRealTimers()
            }
        })

        it('keeps a removed reviewer hidden until the refreshed list arrives', async () => {
            let releaseRefresh: () => void = () => {}
            const heldRefresh = new Promise<void>((resolve) => {
                releaseRefresh = resolve
            })
            let refreshStarted = false
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': async () => {
                        refreshStarted = true
                        await heldRefresh
                        return { results: [{ ...artefact, content: [] }] }
                    },
                },
            })

            expect(logic.values.displayReviewers).toEqual([reviewer])
            logic.actions.updateReviewers([{ github_login: reviewer.github_login! }], [], 'remove')
            expect(logic.values.displayReviewers).toEqual([])

            try {
                await waitFor(() => expect(refreshStarted).toBe(true))
                expect(logic.values.displayReviewers).toEqual([])
                expect(logic.values.isUpdatingReviewers).toBe(true)
            } finally {
                releaseRefresh()
                await expectLogic(logic).toFinishAllListeners()
            }

            expect(logic.values.displayReviewers).toEqual([])
            expect(logic.values.isUpdatingReviewers).toBe(false)
        })

        it('restores the reviewer and allows another edit when saving fails', async () => {
            useMocks({
                put: {
                    '/api/projects/:team_id/signals/reports/:id/reviewers/': [500, { detail: 'Save failed' }],
                },
            })

            logic.actions.updateReviewers([{ github_login: reviewer.github_login! }], [], 'remove')
            expect(logic.values.displayReviewers).toEqual([])
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.displayReviewers).toEqual([reviewer])
            expect(logic.values.isUpdatingReviewers).toBe(false)
        })

        it.each(['add', 'remove'] as const)(
            'sends %s targets and a full list to the project endpoint',
            async (action) => {
                logic.unmount()
                initKeaTests(true, { ...MOCK_DEFAULT_TEAM, id: 99, project_id: MOCK_DEFAULT_PROJECT.id })
                logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
                logic.mount()
                await expectLogic(logic).toFinishAllListeners()
                const added = { ...reviewer, github_login: 'another-reviewer' }
                const targets = [{ github_login: reviewer.github_login! }]
                const fullList = action === 'add' ? [reviewer, added] : [added]
                const save = jest.fn(async (req) => {
                    expect(new URL(req.url).pathname).toBe(
                        `/api/projects/${MOCK_DEFAULT_PROJECT.id}/signals/reports/${REPORT.id}/reviewers/`
                    )
                    expect(await req.json()).toEqual({
                        action,
                        targets,
                        content: fullList.map(({ github_login }) => ({ github_login })),
                    })
                    return { ...artefact, content: fullList }
                })
                useMocks({ put: { '/api/projects/:team_id/signals/reports/:id/reviewers/': save } })
                logic.actions.updateReviewers(targets, fullList, action)
                await expectLogic(logic).toFinishAllListeners()
                expect(save).toHaveBeenCalledTimes(1)
            }
        )

        it('retains saved reviewers and broadcasts their membership if the refresh fails', async () => {
            const savedReviewer = { ...reviewer, user_uuid: 'saved-reviewer-uuid' }
            const bulk = inboxBulkActionsLogic()
            bulk.mount()
            const broadcast = jest.spyOn(bulk.actions, 'reportReviewersChanged')
            useMocks({
                put: {
                    '/api/projects/:team_id/signals/reports/:id/reviewers/': {
                        ...artefact,
                        content: [savedReviewer],
                    },
                },
                get: {
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': [500, { detail: 'Refresh failed' }],
                },
            })
            silenceKeaLoadersErrors()
            try {
                logic.actions.updateReviewers([{ github_login: reviewer.github_login! }], [], 'remove')
                await expectLogic(logic).toFinishAllListeners()
                expect(logic.values.displayReviewers).toEqual([savedReviewer])
                expect(logic.values.isUpdatingReviewers).toBe(false)
                expect(broadcast).toHaveBeenCalledWith(REPORT.id, [savedReviewer.user_uuid], 1)
            } finally {
                resumeKeaLoadersErrors()
                bulk.unmount()
            }
        })

        it('broadcasts saved reviewers when the logic unmounts while the save is in flight', async () => {
            const savedReviewer = { ...reviewer, user_uuid: 'saved-reviewer-uuid' }
            let releaseSave: () => void = () => {}
            const heldSave = new Promise<void>((resolve) => {
                releaseSave = resolve
            })
            let saveStarted = false
            const bulk = inboxBulkActionsLogic()
            bulk.mount()
            const broadcast = jest.spyOn(bulk.actions, 'reportReviewersChanged')
            const toastError = jest.spyOn(lemonToast, 'error')
            useMocks({
                put: {
                    '/api/projects/:team_id/signals/reports/:id/reviewers/': async () => {
                        saveStarted = true
                        await heldSave
                        return { ...artefact, content: [savedReviewer] }
                    },
                },
            })
            try {
                logic.actions.updateReviewers([{ github_login: reviewer.github_login! }], [savedReviewer], 'remove')
                await waitFor(() => expect(saveStarted).toBe(true))
                logic.unmount()
                releaseSave()
                await waitFor(() => expect(broadcast).toHaveBeenCalledWith(REPORT.id, [savedReviewer.user_uuid], 1))
                expect(toastError).not.toHaveBeenCalled()
            } finally {
                releaseSave()
                broadcast.mockRestore()
                toastError.mockRestore()
                bulk.unmount()
            }
        })
    })

    describe('implementationSlotClaim', () => {
        // The claim has to match `_implementation_slot_claim` server-side, or the Create PR action
        // greys out on a report the server would accept. The `completed` rows are the ones that
        // matter: a run that stops without a PR (the agent judged the fix wrong) hands the slot
        // back, so the retry must stay offered.
        it.each([
            { label: 'a task with no run yet', status: null, prUrl: undefined, claim: 'in_flight' },
            { label: 'a not-started run', status: TaskRunStatus.NOT_STARTED, prUrl: undefined, claim: 'in_flight' },
            { label: 'a queued run', status: TaskRunStatus.QUEUED, prUrl: undefined, claim: 'in_flight' },
            { label: 'a run in progress', status: TaskRunStatus.IN_PROGRESS, prUrl: undefined, claim: 'in_flight' },
            { label: 'a completed run with no PR', status: TaskRunStatus.COMPLETED, prUrl: undefined, claim: null },
            { label: 'a failed run', status: TaskRunStatus.FAILED, prUrl: undefined, claim: null },
            { label: 'a cancelled run', status: TaskRunStatus.CANCELLED, prUrl: undefined, claim: null },
            {
                label: 'a completed run that shipped a PR',
                status: TaskRunStatus.COMPLETED,
                prUrl: 'https://github.com/acme/web/pull/1',
                claim: 'shipped_pr',
            },
            {
                label: 'a failed run that shipped a PR',
                status: TaskRunStatus.FAILED,
                prUrl: 'https://github.com/acme/web/pull/1',
                claim: 'shipped_pr',
            },
        ])('$label claims the report implementation slot: $claim', ({ status, prUrl, claim }) => {
            expect(implementationSlotClaim([linkedTask('implementation', status, prUrl)])).toBe(claim)
        })

        it('ignores tasks that are not implementations, and an unloaded list', () => {
            expect(implementationSlotClaim([linkedTask('research', TaskRunStatus.IN_PROGRESS)])).toBeNull()
            expect(implementationSlotClaim([linkedTask('other', TaskRunStatus.IN_PROGRESS)])).toBeNull()
            expect(implementationSlotClaim(null)).toBeNull()
        })
    })

    describe('evidence expansion', () => {
        let logic: ReturnType<typeof inboxReportDetailLogic.build>

        beforeEach(() => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': { results: [] },
                    '/api/projects/:team_id/signals/reports/:id/signals/': {
                        signals: [{ signal_id: 's1' }, { signal_id: 's2' }, { signal_id: 's3' }],
                    },
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                },
            })
            initKeaTests()
            logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            logic.mount()
        })

        afterEach(() => {
            logic.unmount()
        })

        // The disclosure control has to put the value back. Without the collapse case a reader who
        // opens a long evidence list is stuck with it for the rest of the visit to that report.
        it('expands and collapses again', () => {
            expect(logic.values.evidenceExpanded).toBe(false)

            logic.actions.expandEvidence()
            expect(logic.values.evidenceExpanded).toBe(true)

            logic.actions.collapseEvidence()
            expect(logic.values.evidenceExpanded).toBe(false)
        })

        // Reaching past the two shown cards is the only evidence that the limit is set too low, so
        // a silently dropped event would leave the default untestable.
        it('reports the expansion with the number of cards there were to reach for', async () => {
            await expectLogic(logic).toDispatchActions(['loadReportSignalsSuccess'])
            ;(posthog.capture as jest.Mock).mockClear()

            logic.actions.expandEvidence()
            await expectLogic(logic).toFinishAllListeners()

            const reported = (posthog.capture as jest.Mock).mock.calls
                .filter(([event]) => event === INBOX_EVENTS.REPORT_ACTION)
                .map(([, properties]) => [properties.action_type, properties.section, properties.signal_count])
            expect(reported).toEqual([['show_more', 'evidence', 3]])
        })

        // The logic is keyed on the report, which is the only thing keeping one reader's expanded
        // list from following them into the next report they open.
        it('holds the expanded state per report', () => {
            const otherReport = { ...REPORT, id: 'report-9' } as SignalReport
            const otherLogic = inboxReportDetailLogic({ reportId: otherReport.id, report: otherReport })
            otherLogic.mount()

            logic.actions.expandEvidence()

            expect(logic.values.evidenceExpanded).toBe(true)
            expect(otherLogic.values.evidenceExpanded).toBe(false)

            otherLogic.unmount()
        })
    })

    describe('feedback note submission', () => {
        let logic: ReturnType<typeof inboxReportDetailLogic.build>
        let notePosts: number
        let bareRatingPosts: number

        beforeEach(async () => {
            notePosts = 0
            bareRatingPosts = 0
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': { results: [] },
                    '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                },
                post: {
                    '/api/projects/:team_id/signals/reports/:id/feedback/': async ({ request }) => {
                        const body = (await request.json()) as { note?: string }
                        if (body.note) {
                            notePosts += 1
                        } else {
                            bareRatingPosts += 1
                        }
                        return [200, { forwarded: Boolean(body.note) }]
                    },
                },
            })
            initKeaTests()
            logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
        })

        afterEach(() => {
            logic.unmount()
        })

        it.each(['positive', 'negative'] as const)('restores and clears a saved %s rating', async (sentiment) => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment, note: 'Saved note' },
                },
            })
            logic.actions.loadFeedback()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.feedbackSentiment).toBe(sentiment)
            expect(logic.values.feedbackSentNote).toBe('Saved note')
            logic.actions.rateReport(null)
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.feedbackSentiment).toBeNull()
            expect(logic.values.feedbackNoteSent).toBe(false)
        })

        it('keeps the saved rating and note draft when a write fails', async () => {
            logic.actions.rateReport('positive')
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.setFeedbackNoteDraft('Keep this note')
            useMocks({ post: { '/api/projects/:team_id/signals/reports/:id/feedback/': [500, {}] } })
            logic.actions.submitFeedbackNote('Keep this note')
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.feedbackNoteDraft).toBe('Keep this note')
            expect(logic.values.feedbackNoteSent).toBe(false)
            logic.actions.rateReport(null)
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.feedbackSentiment).toBe('positive')
            expect(logic.values.feedbackSubmitting).toBe(false)
        })

        it('posts once on a double-click and lets a revised note through after re-rating', async () => {
            logic.actions.rateReport('positive')
            await expectLogic(logic).toFinishAllListeners()
            // A double-click dispatches submit twice before the first request settles.
            logic.actions.submitFeedbackNote('the repro steps were right')
            logic.actions.submitFeedbackNote('the repro steps were right')
            await expectLogic(logic).toFinishAllListeners()

            // The rating itself posts once (consumption evidence), the note once despite the double-click.
            expect(bareRatingPosts).toBe(1)
            expect(notePosts).toBe(1)
            expect(logic.values.feedbackNoteSubmitting).toBe(false)

            // Re-rating reopens the note flow; the guard must have reset or this submit is silently dropped.
            logic.actions.rateReport('negative')
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.submitFeedbackNote('actually this was stale')
            await expectLogic(logic).toFinishAllListeners()

            expect(bareRatingPosts).toBe(2)
            expect(notePosts).toBe(2)
        })
    })

    describe('PR checks fetching', () => {
        const PR_REPORT = {
            id: 'report-2',
            status: 'ready',
            title: 'Checkout errors spiked',
            implementation_pr_url: 'https://github.com/example/repo/pull/1',
            pull_requests: [1, 2].map((n) => ({
                id: `pr-${n}`,
                url: `https://github.com/example/repo/pull/${n}`,
                state: 'open',
                merged: false,
                review_decision: null,
                merged_at: null,
                claim_id: null,
                attached_at: null,
                attached_by: null,
            })),
        } as unknown as SignalReport

        let logic: ReturnType<typeof inboxReportDetailLogic.build>
        let prChecksRequests: number
        let requestedPrIds: (string | null)[]

        beforeEach(() => {
            prChecksRequests = 0
            requestedPrIds = []
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': { results: [] },
                    '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                    '/api/projects/:team_id/signals/reports/:id/pr_checks/': ({ request }) => {
                        requestedPrIds.push(new URL(request.url).searchParams.get('pull_request_id'))
                        prChecksRequests += 1
                        return [
                            403,
                            {
                                code: 'github_checks_permission_missing',
                                error: "GitHub can't read pull request checks. A project admin must reconnect GitHub and grant the Checks permission.",
                                remediation_url: '/project/2/settings/project-integrations',
                            },
                        ]
                    },
                    '/api/projects/:team_id/signals/reports/:id/pr_comments/': { comments: [] },
                },
            })
            initKeaTests()
            silenceKeaLoadersErrors()
            logic = inboxReportDetailLogic({ reportId: PR_REPORT.id, report: PR_REPORT })
            logic.mount()
        })

        afterEach(() => {
            logic.unmount()
            resumeKeaLoadersErrors()
        })

        it('scopes requests to the selected stack PR and keeps that selection when another layer merges', async () => {
            await expectLogic(logic).toFinishAllListeners()
            expect(requestedPrIds).toEqual(['pr-1'])
            logic.actions.selectPullRequest('https://github.com/example/repo/pull/2')
            await expectLogic(logic).toFinishAllListeners()
            expect(requestedPrIds).toEqual(['pr-1', 'pr-2'])
            logic.actions.setReport({
                ...PR_REPORT,
                pull_requests: PR_REPORT.pull_requests?.map((pr) =>
                    pr.id === 'pr-1' ? { ...pr, merged: true, state: 'merged' } : pr
                ),
            })
            expect(logic.values.selectedPullRequest.id).toBe('pr-2')
        })

        it('does not endlessly retry a failing checks fetch', async () => {
            await expectLogic(logic).toFinishAllListeners()
            expect(prChecksRequests).toBe(1)
            expect(logic.values.prChecksError).toBeTruthy()

            // The shell refreshes the report prop on its list poll; a failed load must not re-fire then.
            logic.actions.setReport(PR_REPORT)
            await expectLogic(logic).toFinishAllListeners()
            expect(prChecksRequests).toBe(1)

            // Two more failures (as the 15s poll would produce) reach the cap and back the poll off.
            logic.actions.loadPrChecks()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.prChecksBackedOff).toBe(false)
            logic.actions.loadPrChecks()
            await expectLogic(logic).toFinishAllListeners()

            expect(prChecksRequests).toBe(3)
            expect(logic.values.prChecksBackedOff).toBe(true)
            expect(logic.values.prChecksError).toBeTruthy()
        })

        it('shows how to restore the GitHub permission', async () => {
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.prChecksError).toEqual({
                message:
                    "GitHub can't read pull request checks. A project admin must reconnect GitHub and grant the Checks permission.",
                remediationUrl: '/project/2/settings/project-integrations',
                code: 'github_checks_permission_missing',
            })
        })

        it.each([
            [
                'an inaccessible repository',
                404,
                {
                    code: 'github_repository_inaccessible',
                    error: "PostHog's GitHub connection can't access example/repo. A project admin must give the GitHub app access to this repository, or reconnect GitHub.",
                    remediation_url: '/project/2/settings/project-integrations',
                },
            ],
            [
                'a suspended GitHub installation',
                403,
                {
                    code: 'github_installation_unavailable',
                    error: "PostHog's GitHub connection is suspended or was uninstalled. A project admin must reconnect GitHub.",
                    remediation_url: '/project/2/settings/project-integrations',
                },
            ],
        ])('links %s to the GitHub settings and stops polling its checks', async (_name, status, inaccessible) => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/pr_checks/': () => {
                        prChecksRequests += 1
                        return [status, inaccessible]
                    },
                    '/api/projects/:team_id/signals/reports/:id/pr_comments/': [status, inaccessible],
                },
            })
            logic.unmount()
            prChecksRequests = 0
            jest.useFakeTimers()
            logic = inboxReportDetailLogic({ reportId: PR_REPORT.id, report: PR_REPORT })
            logic.mount()
            try {
                await jest.advanceTimersByTimeAsync(1000)
                const expected = {
                    message: inaccessible.error,
                    remediationUrl: inaccessible.remediation_url,
                    code: inaccessible.code,
                }
                expect(logic.values.prChecksError).toEqual(expected)
                expect(logic.values.prCommentsError).toEqual(expected)
                expect(prChecksRequests).toBe(1)

                await jest.advanceTimersByTimeAsync(15000 * 20)
                expect(prChecksRequests).toBe(1)
            } finally {
                jest.useRealTimers()
            }
        })
        it('shows a load error when a PR response has no checks or comments', async () => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/pr_checks/': {},
                    '/api/projects/:team_id/signals/reports/:id/pr_comments/': {},
                },
            })
            logic.unmount()
            logic = inboxReportDetailLogic({ reportId: PR_REPORT.id, report: PR_REPORT })
            logic.mount()

            // Without the guard, kea rejects the undefined reducer value instead, and that error is what gets reported.
            await expectLogic(logic)
                .toDispatchActionsInAnyOrder([
                    (action) =>
                        action.type === logic.actionTypes.loadPrChecksFailure &&
                        action.payload.error === 'Invalid PR checks response',
                    (action) =>
                        action.type === logic.actionTypes.loadPrCommentsFailure &&
                        action.payload.error === 'Invalid PR comments response',
                ])
                .toFinishAllListeners()
            expect(logic.values.prChecks).toBeNull()
            expect(logic.values.prComments).toBeNull()
            expect(logic.values.prChecksError?.message).toBe("Couldn't load the PR checks from GitHub.")
            expect(logic.values.prCommentsError?.message).toBe("Couldn't load the PR comments from GitHub.")
        })
    })

    describe('PR response races', () => {
        it.each(['success', 'failure', 'virtual-id-replacement'])('ignores stale PR responses: %s', async (mode) => {
            let releaseA: () => void = () => {}
            let checksStarted: () => void = () => {}
            let commentsStarted: () => void = () => {}
            const heldA = new Promise<void>((resolve) => {
                releaseA = resolve
            })
            const sawChecksA = new Promise<void>((resolve) => {
                checksStarted = resolve
            })
            const sawCommentsA = new Promise<void>((resolve) => {
                commentsStarted = resolve
            })
            let failCurrent = false
            const checksB = [{ id: 'check-b', name: 'B only', status: 'completed', conclusion: 'success' }]
            const commentsB = [{ id: 2, body: 'B only', kind: 'issue' }]
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': { results: [] },
                    '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                    '/api/projects/:team_id/signals/reports/:id/pr_checks/': async ({ request }) => {
                        if (new URL(request.url).searchParams.get('pull_request_id') === 'pr-a') {
                            checksStarted()
                            await heldA
                            return mode === 'failure'
                                ? [504, { error: 'Synthetic upstream timeout' }]
                                : { checks: [{ id: 'check-a', name: 'A only' }] }
                        }
                        return failCurrent ? [504, { error: 'Upstream timeout' }] : { checks: checksB }
                    },
                    '/api/projects/:team_id/signals/reports/:id/pr_comments/': async ({ request }) => {
                        if (new URL(request.url).searchParams.get('pull_request_id') === 'pr-a') {
                            commentsStarted()
                            await heldA
                            return mode === 'failure'
                                ? [504, { error: 'Synthetic upstream timeout' }]
                                : { comments: [{ id: 1, body: 'A only', kind: 'issue' }] }
                        }
                        return failCurrent ? [504, { error: 'Upstream timeout' }] : { comments: commentsB }
                    },
                },
            })
            initKeaTests()
            silenceKeaLoadersErrors()
            const report = {
                id: 'qa-deferred-report',
                status: 'ready',
                title: 'Synthetic selected PR response race',
                pull_requests: ['a', 'b'].map((n) => ({
                    id: `pr-${n}`,
                    url: `https://github.com/example/app/pull/${n === 'a' ? 1 : 2}`,
                    state: 'open',
                    merged: false,
                    review_decision: null,
                    merged_at: null,
                    claim_id: null,
                    attached_at: null,
                    attached_by: null,
                })),
            } as unknown as SignalReport
            const logic = inboxReportDetailLogic({ reportId: report.id, report })
            logic.mount()
            try {
                await Promise.all([sawChecksA, sawCommentsA])
                logic.actions.selectPullRequest('https://github.com/example/app/pull/2')
                await waitFor(() => {
                    expect(logic.values.prChecks).toEqual(checksB)
                    expect(logic.values.prComments).toEqual(commentsB)
                })
                if (mode === 'virtual-id-replacement') {
                    logic.actions.setReport({
                        ...report,
                        pull_requests: report.pull_requests?.map((pr) =>
                            pr.id === 'pr-b' ? { ...pr, id: 'pr-b-persisted' } : pr
                        ),
                    })
                }
                releaseA()
                await expectLogic(logic).toFinishAllListeners()
                expect(logic.values.selectedPullRequest.id).toBe(
                    mode === 'virtual-id-replacement' ? 'pr-b-persisted' : 'pr-b'
                )
                expect(logic.values.prChecks).toEqual(checksB)
                expect(logic.values.prComments).toEqual(commentsB)
                expect(logic.values.prChecksError).toBeNull()
                expect(logic.values.prCommentsError).toBeNull()
                expect(logic.values.prChecksConsecutiveFailures).toBe(0)
                failCurrent = true
                logic.actions.loadPrChecks()
                logic.actions.loadPrComments()
                await expectLogic(logic).toFinishAllListeners()
                expect(logic.values.prChecksError).toBeTruthy()
                expect(logic.values.prCommentsError).toBeTruthy()
                expect(logic.values.prChecksConsecutiveFailures).toBe(1)
            } finally {
                releaseA()
                logic.unmount()
                resumeKeaLoadersErrors()
            }
        })
    })

    describe('report task polling', () => {
        let logic: ReturnType<typeof inboxReportDetailLogic.build>
        let artefactRequests: number

        beforeEach(() => {
            artefactRequests = 0
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': () => {
                        artefactRequests += 1
                        return { results: [] }
                    },
                    '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                },
            })
            initKeaTests()
            logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            logic.mount()
        })

        afterEach(() => {
            logic.unmount()
        })

        it.each([
            { label: 'no linked tasks', tasks: [], polls: false, openTaskIndex: null },
            {
                label: 'an implementation with no run yet',
                tasks: [linkedTask('implementation', null)],
                polls: true,
                openTaskIndex: null,
            },
            {
                label: 'an implementation in progress',
                tasks: [linkedTask('implementation', TaskRunStatus.IN_PROGRESS)],
                polls: true,
                openTaskIndex: 0,
            },
            {
                label: 'a completed implementation',
                tasks: [linkedTask('implementation', TaskRunStatus.COMPLETED)],
                polls: false,
                openTaskIndex: null,
            },
            {
                label: 'a completed implementation with a PR',
                tasks: [
                    linkedTask('implementation', TaskRunStatus.COMPLETED, 'https://github.com/example/repo/pull/1'),
                ],
                polls: false,
                openTaskIndex: 0,
            },
            {
                label: 'a failed implementation',
                tasks: [linkedTask('implementation', TaskRunStatus.FAILED)],
                polls: false,
                openTaskIndex: null,
            },
            {
                label: 'a research task in progress',
                tasks: [linkedTask('research', TaskRunStatus.IN_PROGRESS)],
                polls: true,
                openTaskIndex: null,
            },
            {
                label: 'a discussion in progress',
                tasks: [linkedTask('other', TaskRunStatus.IN_PROGRESS)],
                polls: true,
                openTaskIndex: null,
            },
            {
                label: 'a completed discussion',
                tasks: [linkedTask('other', TaskRunStatus.COMPLETED)],
                polls: false,
                openTaskIndex: null,
            },
            {
                label: 'a discussion and an implementation in progress',
                tasks: [
                    linkedTask('other', TaskRunStatus.IN_PROGRESS),
                    linkedTask('implementation', TaskRunStatus.IN_PROGRESS),
                ],
                polls: true,
                openTaskIndex: 1,
            },
        ])('a ready report with $label polls: $polls', ({ tasks, polls, openTaskIndex }) => {
            logic.actions.loadReportTasksSuccess(tasks)

            expect(logic.values.shouldPollReportTasks).toBe(polls)
            expect(logic.values.reportTaskToOpen).toEqual(openTaskIndex === null ? null : tasks[openTaskIndex])
        })

        it('refreshes the artefact log and the claimant once a PR task starts', async () => {
            await expectLogic(logic).toFinishAllListeners()
            const beforeKickoff = artefactRequests
            const reloadReport = jest.fn()
            const sceneSpy = jest.spyOn(inboxSceneLogic, 'findMounted').mockReturnValue({
                values: { selectedReportId: REPORT.id, selectedReportLoading: false },
                actions: { loadSelectedReport: reloadReport },
            } as unknown as ReturnType<typeof inboxSceneLogic.build>)

            try {
                // Without this the gate keeps reading the pre-kickoff task list, so a ready report offers
                // Create PR a second time and the server answers the press with a 429.
                logic.actions.createPrSuccess()
                await expectLogic(logic).toFinishAllListeners()

                expect(artefactRequests).toBe(beforeKickoff + 1)
                expect(reloadReport).toHaveBeenCalledWith({ id: REPORT.id })
            } finally {
                sceneSpy.mockRestore()
            }
        })

        it.each([SignalReportStatus.RESOLVED, SignalReportStatus.CLOSED, SignalReportStatus.SUPPRESSED])(
            'refreshes Monitoring timing on lifecycle changes before stopping polling for %s',
            async (status) => {
                await expectLogic(logic).toFinishAllListeners()
                logic.unmount()
                jest.useFakeTimers({
                    doNotFake: [
                        'Date',
                        'performance',
                        'queueMicrotask',
                        'setTimeout',
                        'clearTimeout',
                        'setImmediate',
                        'clearImmediate',
                        'nextTick',
                    ],
                })
                let requests = 0
                let reportStatus = SignalReportStatus.MONITORING
                const monitoringReport = { ...REPORT, status: reportStatus }
                const reloadReport = jest.fn()
                const sceneSpy = jest.spyOn(inboxSceneLogic, 'findMounted').mockReturnValue({
                    values: { selectedReportId: REPORT.id, selectedReportLoading: false },
                    actions: { loadSelectedReport: reloadReport },
                } as unknown as ReturnType<typeof inboxSceneLogic.build>)
                const check = {
                    id: 'monitoring-check',
                    status: 'active',
                    updated_at: '2026-09-29T00:00:00Z',
                    monitoring_timing: {
                        state: 'scheduled',
                        started_at: '2026-09-29T00:00:00Z',
                        ends_at: '2026-09-30T00:00:00Z',
                        next_measurement_at: '2026-09-29T18:00:00Z',
                    },
                } as SignalReportCheckApi
                useMocks({
                    get: {
                        '/api/projects/:team_id/signals/reports/:id/checks/': () => {
                            requests += 1
                            return {
                                results: [
                                    {
                                        ...check,
                                        monitoring_timing: [
                                            SignalReportStatus.RESOLVED,
                                            SignalReportStatus.CLOSED,
                                        ].includes(reportStatus)
                                            ? undefined
                                            : {
                                                  ...check.monitoring_timing,
                                                  state:
                                                      reportStatus === SignalReportStatus.SUPPRESSED
                                                          ? 'archived'
                                                          : requests > 1
                                                            ? 'window_ended'
                                                            : 'scheduled',
                                                  next_measurement_at:
                                                      requests > 1
                                                          ? null
                                                          : check.monitoring_timing?.next_measurement_at,
                                              },
                                    },
                                ],
                            }
                        },
                    },
                })
                try {
                    logic = inboxReportDetailLogic({ reportId: REPORT.id, report: monitoringReport })
                    logic.mount()
                    await expectLogic(logic).toFinishAllListeners()
                    const reloadArtefacts = jest.spyOn(logic.actions, 'loadReportArtefacts')
                    expect(requests).toBe(1)
                    jest.advanceTimersByTime(60000)
                    await expectLogic(logic).toFinishAllListeners()
                    expect(requests).toBe(2)
                    expect(reloadReport).toHaveBeenCalledWith({ id: REPORT.id })
                    expect(reloadArtefacts).toHaveBeenCalled()
                    expect(logic.values.reportChecks?.[0].monitoring_timing?.state).toBe('window_ended')
                    inboxReportDetailLogic({ reportId: REPORT.id, report: { ...monitoringReport } })
                    await expectLogic(logic).toFinishAllListeners()
                    expect(requests).toBe(2)
                    reloadArtefacts.mockClear()
                    reloadReport.mockClear()
                    reportStatus = status
                    inboxReportDetailLogic({ reportId: REPORT.id, report: { ...REPORT, status } })
                    await expectLogic(logic).toFinishAllListeners()
                    expect(requests).toBe(3)
                    expect(reloadArtefacts).toHaveBeenCalledTimes(1)
                    expect(logic.values.reportChecks?.[0].monitoring_timing?.state).toBe(
                        status === SignalReportStatus.SUPPRESSED ? 'archived' : undefined
                    )
                    inboxReportDetailLogic({ reportId: REPORT.id, report: { ...REPORT, status } })
                    jest.advanceTimersByTime(60000)
                    await expectLogic(logic).toFinishAllListeners()
                    expect(requests).toBe(3)
                    expect(reloadReport).not.toHaveBeenCalled()
                    expect(reloadArtefacts).toHaveBeenCalledTimes(1)
                } finally {
                    logic.unmount()
                    sceneSpy.mockRestore()
                    jest.useRealTimers()
                }
            }
        )

        it.each([REPORT.id, 'another-report'])(
            'reloads checks and only the selected report %s when a task settles',
            async (selectedReportId) => {
                await expectLogic(logic).toFinishAllListeners()
                const reloadReport = jest.fn()
                const sceneSpy = jest.spyOn(inboxSceneLogic, 'findMounted').mockReturnValue({
                    values: { selectedReportId },
                    actions: { loadSelectedReport: reloadReport },
                } as unknown as ReturnType<typeof inboxSceneLogic.build>)
                const replacement = {
                    id: 'revised-check',
                    status: 'pending',
                    approved_at: null,
                } as SignalReportCheckApi
                let checkRequests = 0
                useMocks({
                    get: {
                        '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                        '/api/projects/:team_id/signals/reports/:id/checks/': () => {
                            checkRequests++
                            return [200, { results: [replacement] }]
                        },
                    },
                })
                logic.actions.loadReportTasksSuccess([linkedTask('other', TaskRunStatus.IN_PROGRESS)])
                await expectLogic(logic).toFinishAllListeners()
                expect(checkRequests).toBe(0)
                logic.actions.loadReportTasksSuccess([linkedTask('other', TaskRunStatus.COMPLETED)])
                await expectLogic(logic).toFinishAllListeners()
                expect(logic.values.shouldPollReportTasks).toBe(false)
                expect(logic.values.reportChecks).toEqual([replacement])
                expect(checkRequests).toBe(1)
                expect(reloadReport).toHaveBeenCalledTimes(selectedReportId === REPORT.id ? 1 : 0)
                if (selectedReportId === REPORT.id) {
                    expect(reloadReport).toHaveBeenCalledWith({ id: REPORT.id })
                }
                logic.actions.loadReportTasksSuccess([linkedTask('other', TaskRunStatus.COMPLETED)])
                await expectLogic(logic).toFinishAllListeners()
                expect(checkRequests).toBe(1)
                expect(reloadReport).toHaveBeenCalledTimes(selectedReportId === REPORT.id ? 1 : 0)
                sceneSpy.mockRestore()
            }
        )

        it('keeps a newer check mutation when an earlier list request returns', async () => {
            await expectLogic(logic).toFinishAllListeners()
            const old = {
                id: 'check-1',
                status: 'active',
                approved_at: null,
                updated_at: '2026-09-29T00:00:00Z',
            } as SignalReportCheckApi
            const approved = { ...old, approved_at: '2026-09-30T00:00:00Z', updated_at: '2026-09-30T00:00:00Z' }
            let releaseResponse!: () => void
            const responseReady = new Promise<void>((resolve) => {
                releaseResponse = resolve
            })
            let requestStarted!: () => void
            const requested = new Promise<void>((resolve) => {
                requestStarted = resolve
            })
            useMocks({
                post: {
                    '/api/projects/:team_id/signals/reports/:id/checks/:check_id/approve/': [200, approved],
                },
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/checks/': async () => {
                        requestStarted()
                        await responseReady
                        return [200, { results: [old] }]
                    },
                },
            })
            logic.actions.loadReportChecksSuccess([old])
            logic.actions.loadReportChecks()
            await requested
            await logic.asyncActions.approveReportCheck(old.id)
            releaseResponse()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.reportChecksError).toBeNull()
            expect(logic.values.reportChecks).toEqual([approved])
        })
    })

    describe('report sidebar alignment', () => {
        const taskRunArtefact = (taskId: string, createdAt: string): Record<string, unknown> => ({
            id: `artefact-${taskId}`,
            type: 'task_run',
            content: { task_id: taskId, product: 'signals', type: 'discussion' },
            created_at: createdAt,
        })

        const useReportTaskMocks = (
            artefactsByReport: Record<string, Record<string, unknown>[]>,
            tasks: Record<string, any>
        ): void => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/:id/feedback_state/': { sentiment: null, note: '' },
                    '/api/projects/:team_id/signals/reports/:id/artefacts/': (req) => {
                        const reportId = String(req.params.id)
                        return { results: artefactsByReport[reportId] ?? [] }
                    },
                    '/api/projects/:team_id/signals/reports/:id/signals/': { signals: [] },
                    '/api/projects/:team_id/signals/reports/:id/checks/': { results: [] },
                    '/api/projects/:team_id/signals/reports/available_reviewers/': [],
                    '/api/projects/:team_id/tasks/:id/': (req) => [200, tasks[String(req.params.id)]],
                },
                post: {
                    '/api/projects/:team/tasks/warm/': { task_id: 'warm-task', run_id: 'warm-run' },
                },
            })
        }

        it('follows the selected report to its active task, then clears it for a report without tasks', async () => {
            const reportB = { ...REPORT, id: 'report-2', title: 'Second report' }
            useReportTaskMocks(
                {
                    [REPORT.id]: [
                        taskRunArtefact('active-task', '2026-01-01T00:00:00Z'),
                        taskRunArtefact('completed-task', '2026-01-02T00:00:00Z'),
                        taskRunArtefact('starting-task', '2026-01-03T00:00:00Z'),
                    ],
                    [reportB.id]: [],
                },
                {
                    'active-task': {
                        id: 'active-task',
                        latest_run: { id: 'active-run', status: TaskRunStatus.IN_PROGRESS },
                    },
                    'completed-task': {
                        id: 'completed-task',
                        latest_run: { id: 'completed-run', status: TaskRunStatus.COMPLETED },
                    },
                    'starting-task': { id: 'starting-task', latest_run: null },
                }
            )
            initKeaTests()
            const kickoff = inboxTaskKickoffLogic()
            const runner = runnerPanelLogic({ panelId: REPORT_AI_PANEL_ID })
            const unmountKickoff = kickoff.mount()
            const unmountRunner = runner.mount()
            sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Max, REPORT_AI_PANEL)
            const reportALogic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            reportALogic.mount()
            try {
                await expectLogic(reportALogic).toFinishAllListeners()
                expect(runner.values.activeCreation).toMatchObject({
                    taskId: 'active-task',
                    runId: 'active-run',
                })

                reportALogic.unmount()
                const reportBLogic = inboxReportDetailLogic({ reportId: reportB.id, report: reportB })
                reportBLogic.mount()
                try {
                    expect(kickoff.values.reportChatContext?.report.id).toBe(reportB.id)
                    expect(runner.values.activeCreation).toBeNull()
                    await expectLogic(reportBLogic).toFinishAllListeners()
                    expect(runner.values.activeCreation).toBeNull()
                } finally {
                    reportBLogic.unmount()
                }
            } finally {
                reportALogic.unmount()
                unmountRunner()
                unmountKickoff()
            }
        })

        it('leaves a generic PostHog AI sidebar unchanged', async () => {
            useReportTaskMocks({ [REPORT.id]: [] }, {})
            initKeaTests()
            const kickoff = inboxTaskKickoffLogic()
            const runner = runnerPanelLogic({ panelId: REPORT_AI_PANEL_ID })
            const unmountKickoff = kickoff.mount()
            const unmountRunner = runner.mount()
            runner.actions.setActiveCreation({ streamKey: 'generic-run', taskId: 'generic-task', runId: 'generic-run' })
            sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Max)
            const logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            logic.mount()
            try {
                await expectLogic(logic).toFinishAllListeners()
                expect(runner.values.activeCreation).toMatchObject({ taskId: 'generic-task', runId: 'generic-run' })
                expect(kickoff.values.reportChatContext).toBeNull()
            } finally {
                logic.unmount()
                unmountRunner()
                unmountKickoff()
            }
        })

        it('does not reopen a linked task after the user goes back', async () => {
            useReportTaskMocks(
                { [REPORT.id]: [taskRunArtefact('linked-task', '2026-01-01T00:00:00Z')] },
                {
                    'linked-task': {
                        id: 'linked-task',
                        latest_run: { id: 'linked-run', status: TaskRunStatus.IN_PROGRESS },
                    },
                }
            )
            initKeaTests()
            const kickoff = inboxTaskKickoffLogic()
            const runner = runnerPanelLogic({ panelId: REPORT_AI_PANEL_ID })
            const unmountKickoff = kickoff.mount()
            const unmountRunner = runner.mount()
            sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Max, REPORT_AI_PANEL)
            const logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            logic.mount()
            try {
                await expectLogic(logic).toFinishAllListeners()
                expect(runner.values.activeCreation?.taskId).toBe('linked-task')

                runner.actions.goBack()
                logic.actions.loadReportTasksSuccess(logic.values.reportTasks ?? [])

                expect(runner.values.activeCreation).toBeNull()
            } finally {
                logic.unmount()
                unmountRunner()
                unmountKickoff()
            }
        })

        it('opens the linked task once a load after a transient task failure succeeds', async () => {
            const linkedTask = {
                id: 'linked-task',
                latest_run: { id: 'linked-run', status: TaskRunStatus.IN_PROGRESS },
            }
            let taskFetchFails = true
            useReportTaskMocks({ [REPORT.id]: [taskRunArtefact(linkedTask.id, '2026-01-01T00:00:00Z')] }, {})
            useMocks({
                get: {
                    '/api/projects/:team_id/tasks/:id/': () =>
                        taskFetchFails ? [500, { detail: 'Server error' }] : [200, linkedTask],
                },
                post: { '/api/projects/:team/tasks/:taskId/runs/:runId/cancel/': {} },
            })
            initKeaTests()
            const kickoff = inboxTaskKickoffLogic()
            const runner = runnerPanelLogic({ panelId: REPORT_AI_PANEL_ID })
            const unmountKickoff = kickoff.mount()
            const unmountRunner = runner.mount()
            sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Max, REPORT_AI_PANEL)
            const logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            logic.mount()
            try {
                await expectLogic(logic).toFinishAllListeners()
                expect(runner.values.activeCreation).toBeNull()

                taskFetchFails = false
                await expectLogic(logic, () => logic.actions.loadReportTasks()).toFinishAllListeners()

                expect(runner.values.activeCreation).toMatchObject({ taskId: 'linked-task', runId: 'linked-run' })
            } finally {
                logic.unmount()
                unmountRunner()
                unmountKickoff()
            }
        })

        it('keeps a chat the user opens before the first task load finishes', async () => {
            const linkedTask = {
                id: 'linked-task',
                latest_run: { id: 'linked-run', status: TaskRunStatus.IN_PROGRESS },
            }
            let releaseTask!: () => void
            const taskGate = new Promise<void>((resolve) => {
                releaseTask = resolve
            })
            useReportTaskMocks({ [REPORT.id]: [taskRunArtefact(linkedTask.id, '2026-01-01T00:00:00Z')] }, {})
            useMocks({
                get: {
                    '/api/projects/:team_id/tasks/:id/': async () => {
                        await taskGate
                        return [200, linkedTask]
                    },
                },
            })
            initKeaTests()
            const kickoff = inboxTaskKickoffLogic()
            const runner = runnerPanelLogic({ panelId: REPORT_AI_PANEL_ID })
            const unmountKickoff = kickoff.mount()
            const unmountRunner = runner.mount()
            sidePanelStateLogic.actions.openSidePanel(SidePanelTab.Max, REPORT_AI_PANEL)
            const logic = inboxReportDetailLogic({ reportId: REPORT.id, report: REPORT })
            logic.mount()
            try {
                kickoff.actions.openReportDiscussion(REPORT, 'https://example.com/report')
                releaseTask()
                await expectLogic(logic).toFinishAllListeners()

                expect(logic.values.reportTasks?.map((entry) => entry.task.id)).toEqual(['linked-task'])
                expect(runner.values.activeCreation).toBeNull()
            } finally {
                logic.unmount()
                unmountRunner()
                unmountKickoff()
            }
        })
    })
})
