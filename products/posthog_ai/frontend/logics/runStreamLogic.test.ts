import { getContext } from 'kea'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import api from 'lib/api'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { projectLogic } from 'scenes/projectLogic'

import type { AttachedContextItem } from '~/layout/ai/attachedContext'
import { attachedContextLogic } from '~/layout/ai/attachedContextLogic'
import { initKeaTests } from '~/test/init'

import {
    tasksRunsCommandCreate,
    tasksRunsComputeUsageRetrieve,
    tasksRunsRetrieve,
    tasksRunsStreamTokenRetrieve,
} from 'products/tasks/frontend/generated/api'
import {
    ComputeBillingMeterEnumApi,
    type TaskRunComputeUsageResponseApi,
    type TaskRunDetailDTOApi,
} from 'products/tasks/frontend/generated/api.schemas'

import logPageFixtures from '../../../tasks/backend/tests/fixtures/log_pages.json'
import { lookupToolRenderer, toolRegistry } from '../components/tool/toolRegistry'
import { extractQueryResult } from '../components/tool/widgets/extractors'
import { turnSuggestionsStateRetrieve } from '../generated/api'
import { defaultPermissionDecision } from '../policy/toolPolicy'
import type { ThreadItem } from '../types/streamTypes'
import { TaskRunEnvironment, TaskRunStatus } from '../types/taskTypes'
import type { PermissionRequestFrame, StoredLogEntry } from '../types/wireTypes'
import { contextItemLine, wrapWithPosthogContext } from '../utils/posthogContextBlock'
import { resolveToolCall } from '../utils/toolResolver'
import { SUGGESTION_FRAMES } from '../utils/turnSuggestionFixtures'
import { computeTurnTrailers } from '../utils/turnTrailers'
import {
    appendToRunLog,
    emptyRunLog,
    extractRunArtifacts,
    type FoldCheckpoint,
    foldLogFromCheckpoint,
    foldLogToThread,
    type HistoryPage,
    mapHttpStatusToStreamError,
    MAX_CUMULATIVE_RECONNECT_ATTEMPTS,
    MAX_HISTORY_FETCH_ATTEMPTS,
    MAX_SSE_RECONNECT_ATTEMPTS,
    mergeCoalescedRunLog,
    mergeRunArtifacts,
    parsePermissionRequestFrame,
    readFullThread,
    reconnectDelayMs,
    reconcileRunLog,
    resolveStreamTarget,
    runStreamLogic,
    SSE_HEALTHY_CONNECTION_MS,
    SSE_RECONNECT_BASE_DELAY_MS,
    SSE_RECONNECT_MAX_DELAY_MS,
} from './runStreamLogic'
import { toolStreamEventsLogic } from './toolStreamEventsLogic'

jest.mock('../generated/api', () => ({
    turnSuggestionsStateRetrieve: jest.fn(),
}))

jest.mock('products/tasks/frontend/generated/api', () => ({
    tasksRunsRetrieve: jest.fn(),
    tasksRunsCommandCreate: jest.fn(),
    tasksRunsStreamTokenRetrieve: jest.fn(),
    tasksRunsComputeUsageRetrieve: jest.fn(),
}))

function runComputeUsage(computeCostUsd: number): TaskRunComputeUsageResponseApi {
    return {
        compute_cost_usd: computeCostUsd,
        billing_meter: computeCostUsd ? ComputeBillingMeterEnumApi.AiCredits : null,
    }
}

function notification(method: string, params: Record<string, unknown>): StoredLogEntry {
    return {
        type: 'notification',
        notification: { method, params },
        ...(method.startsWith('_posthog/permission_') ? { source_run_id: 'run-1' } : {}),
    }
}

function sessionUpdate(update: Record<string, unknown>): StoredLogEntry {
    return notification('session/update', { update })
}

function sessionPrompt(text: string, sessionId: string = 'session-1'): StoredLogEntry {
    return notification('session/prompt', {
        sessionId,
        prompt: [{ type: 'text', text }],
    })
}

function legacyNotification(method: string, params: Record<string, unknown>): Record<string, unknown> {
    return { notification: { method, params } }
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (error: unknown) => void } {
    let resolve!: (value: T) => void
    let reject!: (error: unknown) => void
    const promise = new Promise<T>((res, rej) => {
        resolve = res
        reject = rej
    })
    return { promise, resolve, reject }
}

type ReaderResult = { done: false; value: Uint8Array } | { done: true; value: undefined }

/**
 * Stand-in for one `api.tasks.runs.openStream` connection. Backs a fetch-style streaming `Response`
 * whose `body.getReader()` the logic pumps through `eventsource-parser`. Tests drive it by emitting
 * SSE-encoded frames; each `emit*` resolves the logic's pending `reader.read()` and drains the
 * microtask queue so the dispatched actions have settled before the test asserts.
 */
interface MockStreamOptions {
    signal: AbortSignal
    lastEventId?: string
    startLatest?: boolean
    proxyTarget?: { baseUrl: string; token: string }
}

class MockStreamConnection {
    readonly options: MockStreamOptions
    private pendingRead: ((r: ReaderResult) => void) | null = null
    private queued: ReaderResult[] = []
    private encoder = new TextEncoder()

    constructor(options: MockStreamOptions) {
        this.options = options
        // Teardown (dispose 'event-source') aborts the signal — unblock any pending read so the
        // logic's loop sees `done`/`aborted` and exits without scheduling a reconnect.
        options.signal.addEventListener('abort', () => this.deliver({ done: true, value: undefined }))
    }

    /** Mirrors `MockEventSource.closed`: the logic aborted the fetch (teardown / terminal / close). */
    get closed(): boolean {
        return this.options.signal.aborted
    }

    response(): Response {
        const reader = {
            read: (): Promise<ReaderResult> => {
                const next = this.queued.shift()
                if (next) {
                    return Promise.resolve(next)
                }
                if (this.options.signal.aborted) {
                    return Promise.resolve({ done: true, value: undefined })
                }
                return new Promise<ReaderResult>((resolve) => {
                    this.pendingRead = resolve
                })
            },
        }
        return { body: { getReader: () => reader } } as unknown as Response
    }

    private deliver(result: ReaderResult): void {
        if (this.pendingRead) {
            const resolve = this.pendingRead
            this.pendingRead = null
            resolve(result)
        } else {
            this.queued.push(result)
        }
    }

    private encodeFrame(fields: { data: string; event?: string; id?: string }): Uint8Array {
        const parts: string[] = []
        if (fields.event) {
            parts.push(`event: ${fields.event}`)
        }
        if (fields.id) {
            parts.push(`id: ${fields.id}`)
        }
        parts.push(`data: ${fields.data}`)
        return this.encoder.encode(parts.join('\n') + '\n\n')
    }

    /** The connection opens automatically once `openStream` resolves; this just drains the queue. */
    async emitOpen(): Promise<void> {
        await flushPromises()
    }

    /** Emit a default-channel data frame (optionally with the SSE `id:` = Redis stream id). */
    async emitMessage(data: object, id?: string): Promise<void> {
        this.deliver({ done: false, value: this.encodeFrame({ data: JSON.stringify(data), id }) })
        await flushPromises()
    }

    /** Emit a named `event: error` envelope frame. */
    async emitErrorFrame(envelope: Record<string, unknown>): Promise<void> {
        this.deliver({ done: false, value: this.encodeFrame({ data: JSON.stringify(envelope), event: 'error' }) })
        await flushPromises()
    }

    /** Emit a named `event: end` control frame (a rotation or a resync) without closing the body. */
    async emitEndFrame(payload: Record<string, unknown>): Promise<void> {
        this.deliver({ done: false, value: this.encodeFrame({ data: JSON.stringify(payload), event: 'end' }) })
        await flushPromises()
    }

    /** Emit the durable `event: stream-end` end-of-run sentinel, then close the body. */
    async emitStreamEnd(): Promise<void> {
        this.deliver({
            done: false,
            value: this.encodeFrame({ data: JSON.stringify({ status: 'complete' }), event: 'stream-end' }),
        })
        await flushPromises()
        this.deliver({ done: true, value: undefined })
        await flushPromises()
    }

    /** Server cleanly closes the stream body → the logic treats it as a drop. */
    async emitClose(): Promise<void> {
        this.deliver({ done: true, value: undefined })
        await flushPromises()
    }
}

class MockStream {
    static connections: MockStreamConnection[] = []

    static latest(): MockStreamConnection {
        return MockStream.connections[MockStream.connections.length - 1]
    }

    static reset(): void {
        MockStream.connections = []
    }

    /** Install the `api.tasks.runs.openStream` spy that records and backs each connection. */
    static install(): void {
        jest.spyOn(api.tasks.runs, 'openStream').mockImplementation((_taskId, _runId, options) => {
            const connection = new MockStreamConnection(options)
            MockStream.connections.push(connection)
            return Promise.resolve(connection.response())
        })
    }
}

describe('runStreamLogic', () => {
    let logic: ReturnType<typeof runStreamLogic.build>

    beforeEach(() => {
        window.localStorage.clear()
        initKeaTests()
        // The logic mirrors the live resume cursor to sessionStorage — clear it so a cursor written
        // by one test can't seed another test's reconnect.
        window.sessionStorage.clear()
        MockStream.reset()
        MockStream.install()
        jest.mocked(tasksRunsRetrieve)
            .mockReset()
            .mockResolvedValue({ status: 'in_progress' } as TaskRunDetailDTOApi)
        jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])
        jest.spyOn(api.tasks.runs, 'getLogPage').mockImplementation(async (taskId, runId, options) => {
            const entries = await api.tasks.runs.getLogEntries(taskId, runId, options)
            return {
                entries,
                offset: 0,
                count: entries.length,
                preamble: 0,
                turnsBefore: 0,
                origin: '',
                indexed: false,
            }
        })
        jest.mocked(turnSuggestionsStateRetrieve).mockReset().mockResolvedValue({ muted: false, resolved_turns: [] })
        jest.mocked(tasksRunsComputeUsageRetrieve).mockReset().mockResolvedValue(runComputeUsage(0))
        projectLogic.mount()
        projectLogic.actions.loadCurrentProjectSuccess({ id: 997 } as any)
        ;(tasksRunsCommandCreate as jest.Mock)
            .mockReset()
            .mockResolvedValue({ jsonrpc: '2.0', result: { resolved: true } })
        logic = runStreamLogic({ streamKey: 'test-conversation', conversationId: 'test-conversation' })
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        jest.restoreAllMocks()
    })

    describe('ingestAcpFrame replay', () => {
        it('omits imported timing and resumes timing on the next native run', () => {
            const frames = [
                notification('_posthog/run_started', { imported: true }),
                sessionUpdate({ sessionUpdate: 'tool_call', toolCallId: 'imported', status: 'completed' }),
                notification('_posthog/run_started', {}),
                sessionUpdate({ sessionUpdate: 'tool_call', toolCallId: 'native', status: 'in_progress' }),
                sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'native', status: 'completed' }),
                sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'missing-start', status: 'completed' }),
            ]
            const result = foldLogToThread(
                frames.map((entry, index) => ({
                    source: 'replay',
                    entry: { ...entry, timestamp: new Date((index + 1) * 1000).toISOString() },
                })),
                { isResumeRun: true }
            )
            expect(result.threadItems.find((item) => item.id === 'imported')?.startedAt).toBeUndefined()
            expect(result.threadItems.find((item) => item.id === 'native')).toMatchObject({
                startedAt: 4000,
                endedAt: 5000,
            })
            expect(result.threadItems.find((item) => item.id === 'missing-start')?.startedAt).toBeUndefined()
        })

        it('folds the same thread when it resumes from the last completed turn', () => {
            const frames: [StoredLogEntry, 'live' | 'replay'][] = [
                [notification('_posthog/run_started', {}), 'replay'],
                [notification('_posthog/user_message', { content: 'first question' }), 'replay'],
                [sessionUpdate({ sessionUpdate: 'tool_call', toolCallId: 'slow', status: 'in_progress' }), 'replay'],
                [sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'slow', title: 'Reading' }), 'replay'],
                [sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'first answer' } }), 'replay'],
                [notification('_client/human_message', { content: 'queued follow-up' }), 'live'],
                [notification('_posthog/turn_complete', { traceId: 'trace-1' }), 'live'],
                [notification('_posthog/turn_suggestion', SUGGESTION_FRAMES.scout), 'live'],
                [notification('_posthog/turn_suggestion_resolved', { turnIndex: 0, outcome: 'accepted' }), 'live'],
                [notification('_posthog/user_message', { content: 'queued follow-up' }), 'live'],
                [sessionUpdate({ sessionUpdate: 'user_message_chunk', content: { text: 'queued follow-up' } }), 'live'],
                [sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'slow', status: 'completed' }), 'live'],
                [sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'second ' } }), 'live'],
                [notification('_posthog/console', { level: 'debug', message: 'tick' }), 'live'],
                [sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'answer' } }), 'live'],
                [notification('_posthog/turn_complete', { traceId: 'trace-2' }), 'live'],
                [notification('_client/human_message', { content: 'third question' }), 'live'],
                [sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'slow', rawOutput: 'late' }), 'live'],
                [sessionUpdate({ sessionUpdate: 'tool_call', toolCallId: 'fast', status: 'in_progress' }), 'live'],
                [sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'third' } }), 'live'],
                [sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'slow', status: 'failed' }), 'live'],
                [sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'fast', status: 'completed' }), 'live'],
                [sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'third answer' } }), 'live'],
            ]
            const options = { isResumeRun: false, taskId: 'task-1' }

            let log = emptyRunLog()
            let checkpoint: FoldCheckpoint | null = null
            frames.forEach(([entry, source], index) => {
                log = appendToRunLog(log, [
                    { source, entry: { ...entry, timestamp: new Date((index + 1) * 1000).toISOString() } },
                ])
                const resumed = foldLogFromCheckpoint(log.entries, options, checkpoint)
                checkpoint = resumed.checkpoint
                expect(resumed.folded).toEqual(foldLogToThread(log.entries, options))
            })
            expect(checkpoint!.entries.at(-1)?.entry.notification.params).toEqual({ traceId: 'trace-2' })
            expect(foldLogToThread(log.entries, options).turnSuggestions.outcomes.get(0)).toEqual('accepted')
        })

        it.each([
            {
                label: 'a debug row stays whole',
                interloper: notification('_posthog/console', { level: 'debug', message: 'Refresh session requested' }),
                expected: ['the snapshot runner stops waiting on a skeleton'],
            },
            {
                label: 'a tool call splits at the boundary',
                interloper: sessionUpdate({ sessionUpdate: 'tool_call', toolCallId: 'tc-1', status: 'in_progress' }),
                expected: ['the snapshot runner stops wa', 'iting on a skeleton'],
            },
        ])('a streamed answer interrupted by $label', ({ interloper, expected }) => {
            const frames = [
                sessionUpdate({
                    sessionUpdate: 'agent_message_chunk',
                    messageId: 'm-1',
                    content: { type: 'text', text: 'the snapshot runner stops wa' },
                }),
                interloper,
                sessionUpdate({
                    sessionUpdate: 'agent_message_chunk',
                    messageId: 'm-1',
                    content: { type: 'text', text: 'iting on a skeleton' },
                }),
            ]

            const result = foldLogToThread(
                frames.map((entry) => ({ source: 'replay' as const, entry })),
                { isResumeRun: false }
            )

            // A debug row renders nothing for most viewers, so a split there would have no visible cause.
            expect(
                result.threadItems.filter((item) => item.type === 'assistant_message').map((item) => item.text)
            ).toEqual(expected)
        })

        it.each([
            ['Claude', 'live'],
            ['Claude', 'history'],
            ['Codex', 'live'],
            ['Codex', 'history'],
        ])('routes %s %s ACP results to the query widget', async (agent, source) => {
            const query = { kind: 'TrendsQuery', series: [] }
            const rawOutput = {
                content: [{ type: 'text', text: 'No matching events' }],
                _meta: { 'com.posthog.mcp/app_data': { query, results: [] } },
            }
            const toolCall = {
                sessionUpdate: 'tool_call',
                toolCallId: 'query-1',
                rawInput: { command: 'call query-trends {}' },
                _meta:
                    agent === 'Claude'
                        ? { claudeCode: { toolName: 'mcp__posthog__exec' } }
                        : { posthog: { toolName: 'mcp__posthog__exec', mcp: { server: 'posthog', tool: 'exec' } } },
            }
            const frames =
                source === 'history'
                    ? [sessionUpdate({ ...toolCall, status: 'completed', rawOutput })]
                    : [
                          sessionUpdate({ ...toolCall, status: 'in_progress' }),
                          sessionUpdate({
                              sessionUpdate: 'tool_call_update',
                              toolCallId: 'query-1',
                              status: 'completed',
                              rawOutput,
                          }),
                      ]
            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const invocation = logic.values.toolInvocations.get('query-1')!
            const resolved = resolveToolCall(invocation)
            expect(lookupToolRenderer(resolved.resolvedKey, resolved.innerToolName != null).Renderer).toBe(
                toolRegistry.lookup('query-trends')?.Renderer
            )
            expect(
                extractQueryResult({
                    ...resolved,
                    id: invocation.toolCallId,
                    rawServerName: invocation.rawServerName,
                    rawToolName: invocation.rawToolName,
                    rawInput: invocation.input,
                    rawOutput: invocation.output,
                    content: invocation.contentBlocks,
                    status: invocation.status,
                })?.content.query
            ).toEqual(query)
        })

        it('folds a stream of StoredLogEntry frames into thread items', async () => {
            const rawOutput = {
                content: [{ type: 'text', text: '1 row' }],
                _meta: { 'com.posthog.mcp/app_data': { query: { kind: 'HogQLQuery', query: 'select 1' }, rows: 1 } },
            }
            const frames: StoredLogEntry[] = [
                notification('_posthog/run_started', {}),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { text: 'Hel' } }),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { text: 'lo' } }),
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'Hello' } }),
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't1',
                    serverName: 'posthog',
                    toolName: 'exec',
                    rawInput: { command: 'call execute-sql {"query":"select 1"}' },
                    status: 'in_progress',
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 't1',
                    status: 'completed',
                    rawOutput,
                    content: [{ type: 'text', text: 'done' }],
                }),
                notification('_posthog/turn_complete', {}),
            ]
            frames.forEach((frame, index) => {
                frame.timestamp = new Date((index + 1) * 1000).toISOString()
            })

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            expect(logic.values.runStarted).toEqual(true)
            expect(logic.values.turnComplete).toEqual(true)

            const assistantItem = logic.values.threadItems.find((item) => item.type === 'assistant_message')
            expect(assistantItem?.text).toEqual('Hello')
            expect(assistantItem?.complete).toEqual(true)

            const toolItem = logic.values.threadItems.find((item) => item.type === 'tool_invocation')
            expect(toolItem?.toolCallId).toEqual('t1')
            expect(toolItem).toMatchObject({ startedAt: 5000, endedAt: 6000 })
            expect(assistantItem).toMatchObject({ startedAt: 2000, endedAt: 4000 })

            const invocation = logic.values.toolInvocations.get('t1')
            expect(invocation?.rawServerName).toEqual('posthog')
            expect(invocation?.rawToolName).toEqual('exec')
            expect(invocation?.input).toEqual({ command: 'call execute-sql {"query":"select 1"}' })
            expect(invocation?.status).toEqual('completed')
            expect(invocation?.output).toEqual(rawOutput)
            expect(invocation?.contentBlocks).toEqual([{ type: 'text', text: 'done' }])

            expect(logic.values.threadItems.some((item) => item.type === 'turn_separator')).toEqual(true)
        })

        it('follows the latest run_started conversationClear advertisement', async () => {
            // A run served by a capable agent followed by one whose agent does not advertise
            // the capability (an agent rollback): the gate must drop, or the client records a
            // clear boundary the current agent ignores on resume.
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/run_started', { conversationClear: true }))
            }).toMatchValues({ conversationClearSupported: true })

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
            }).toMatchValues({ conversationClearSupported: false })
        })

        it('sets currentMode on a current_mode_update frame', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'current_mode_update', currentModeId: 'plan' })
                )
            }).toFinishAllListeners()

            expect(logic.values.currentMode).toEqual('plan')
        })

        it.each([
            [
                'both values',
                [
                    { id: 'model', currentValue: 'claude-opus-4-8' },
                    { id: 'effort', currentValue: 'high' },
                ],
                ['claude-opus-4-8', 'high'],
            ],
            [
                'a model alone keeps the last effort',
                [{ id: 'model', currentValue: 'claude-opus-4-8' }],
                ['claude-opus-4-8', 'low'],
            ],
        ])(
            'reads the confirmed model and effort off a config_option_update frame: %s',
            async (_name, configOptions, expected) => {
                logic.actions.setSessionConfig(null, 'low')
                await expectLogic(logic, () => {
                    logic.actions.ingestAcpFrame(
                        sessionUpdate({ sessionUpdate: 'config_option_update', configOptions })
                    )
                }).toFinishAllListeners()

                expect([logic.values.sessionModel, logic.values.sessionEffort]).toEqual(expected)
            }
        )

        it('forgets the confirmed model and effort at the next run boundary', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'config_option_update',
                        configOptions: [
                            { id: 'model', currentValue: 'claude-opus-4-8' },
                            { id: 'effort', currentValue: 'high' },
                        ],
                    })
                )
                logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
            }).toFinishAllListeners()

            expect([logic.values.sessionModel, logic.values.sessionEffort]).toEqual([null, null])
        })

        it('replaces availableCommands on each available_commands_update frame', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'available_commands_update',
                        availableCommands: [
                            { name: 'compact', description: 'Compact the conversation', input: null },
                            { name: 'querying-posthog-data', description: 'Query data', input: { hint: 'question' } },
                            { description: 'no name, dropped' },
                        ],
                    })
                )
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'available_commands_update',
                        availableCommands: [{ name: '/clear', description: 'Clear history' }],
                    })
                )
            }).toFinishAllListeners()

            expect(logic.values.availableCommands).toEqual([{ name: 'clear', description: 'Clear history' }])
        })

        it('sets currentProgress on a _posthog/progress frame and clears it on turn complete', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/progress', { label: 'Querying events' }))
            }).toFinishAllListeners()

            expect(logic.values.currentProgress).toEqual('Querying events')

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
            }).toFinishAllListeners()

            expect(logic.values.currentProgress).toBeNull()
        })

        it('drives terminal status off handleTerminalStatus', async () => {
            await expectLogic(logic, () => {
                logic.actions.handleTerminalStatus({ status: 'completed' })
            }).toFinishAllListeners()

            expect(logic.values.currentRunStatus).toEqual('completed')
        })
    })

    describe('tool stream events', () => {
        const issueCall = sessionUpdate({
            sessionUpdate: 'tool_call',
            toolCallId: 'tse1',
            serverName: 'github',
            toolName: 'create_issue',
            status: 'in_progress',
        })
        const issueDone = sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'tse1', status: 'completed' })

        it('publishes live tool and turn-complete events while replay only reaches includeReplay tool listeners', async () => {
            const liveListener = jest.fn()
            const replayListener = jest.fn()
            const turnCompleteListener = jest.fn()
            // The bus is connect-mounted by the stream logic, so listeners can register directly.
            toolStreamEventsLogic.actions.registerToolListener('live', {
                tools: ['create_issue'],
                onEvent: liveListener,
                onTurnComplete: turnCompleteListener,
            })
            toolStreamEventsLogic.actions.registerToolListener('replay', {
                tools: '*',
                onEvent: replayListener,
                includeReplay: true,
            })

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(issueCall)
                logic.actions.ingestAcpFrame(issueDone)
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
            }).toFinishAllListeners()

            expect(liveListener.mock.calls.map(([event]) => [event.phase, event.toolName])).toEqual([
                ['started', 'create_issue'],
                ['completed', 'create_issue'],
            ])

            liveListener.mockClear()
            replayListener.mockClear()
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'tool_call',
                        toolCallId: 'tse2',
                        serverName: 'github',
                        toolName: 'create_issue',
                        status: 'in_progress',
                    }),
                    'replay'
                )
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}), 'replay')
            }).toFinishAllListeners()

            expect(liveListener).not.toHaveBeenCalled()
            expect(replayListener).toHaveBeenCalledTimes(1)
            expect(replayListener.mock.calls[0][0].source).toEqual('replay')
            expect(turnCompleteListener).toHaveBeenCalledTimes(1)
            expect(turnCompleteListener).toHaveBeenCalledWith({ streamKey: 'test-conversation' })
        })

        it('resolves a live completion against a tool_call ingested during replay with no replay listener', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            const liveListener = jest.fn()
            toolStreamEventsLogic.actions.registerToolListener('live-only', {
                tools: ['create_issue'],
                onEvent: liveListener,
            })

            await expectLogic(logic, () => {
                // No replay subscriber registered, so this frame emits nothing on the bus, but the
                // live terminal update must still resolve its name and phase off it.
                logic.actions.ingestAcpFrame(issueCall, 'replay')
                logic.actions.ingestAcpFrame(issueDone, 'live')
            }).toFinishAllListeners()

            expect(liveListener.mock.calls.map(([event]) => [event.phase, event.toolName])).toEqual([
                ['completed', 'create_issue'],
            ])
            expect(captureSpy.mock.calls.filter((c) => c[0] === 'tool_call_completed')).toHaveLength(1)
        })
    })

    describe('showThinkingIndicator', () => {
        it.each(['in_progress', 'completed', 'failed'] as const)(
            'does not repeat the startup loader after a %s progress step',
            async (status) => {
                logic.actions.setRunOpening(true)
                expect(logic.values.showThinkingIndicator).toBe(true)

                await expectLogic(logic, () => {
                    logic.actions.ingestAcpFrame(
                        notification('_posthog/progress', {
                            group: 'setup:run-1',
                            step: 'sandbox',
                            status,
                            label: 'Sandbox setup',
                        })
                    )
                }).toFinishAllListeners()

                expect(logic.values.showThinkingIndicator).toBe(false)

                logic.actions.reset()
                logic.actions.setRunOpening(true)
                expect(logic.values.showThinkingIndicator).toBe(true)
            }
        )

        it('does not show startup progress after a delivery error', () => {
            logic.actions.sseOpened()
            logic.actions.pushErrorItem('Unable to deliver the message')
            expect(logic.values.showThinkingIndicator).toBe(false)
        })

        const runStartedFrame = notification('_posthog/run_started', {})
        const messageChunk = sessionUpdate({
            sessionUpdate: 'agent_message_chunk',
            messageId: 'm1',
            content: { text: 'Hi' },
        })
        const messageFinal = sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'Hi' } })
        const toolStart = sessionUpdate({
            sessionUpdate: 'tool_call',
            toolCallId: 't1',
            serverName: 'posthog',
            toolName: 'exec',
            status: 'in_progress',
        })
        const toolDone = sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 't1', status: 'completed' })
        const progressActive = notification('_posthog/progress', {
            group: 'g',
            step: 's',
            label: 'Working',
            status: 'in_progress',
        })
        const turnComplete = notification('_posthog/turn_complete', {})

        it.each<[string, StoredLogEntry[], boolean]>([
            ['idle gap after run start shows the loader', [runStartedFrame], true],
            ['a streaming answer hides the loader', [runStartedFrame, messageChunk], false],
            ['a finalized answer mid-turn shows the loader', [runStartedFrame, messageChunk, messageFinal], true],
            ['a running tool hides the loader', [runStartedFrame, toolStart], false],
            ['a completed tool shows the loader', [runStartedFrame, toolStart, toolDone], true],
            ['a running progress step hides the loader', [runStartedFrame, progressActive], false],
            ['no run in flight hides the loader', [], false],
            ['a completed turn hides the loader', [runStartedFrame, messageFinal, turnComplete], false],
        ])('%s', async (_name, frames, expected) => {
            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            expect(logic.values.showThinkingIndicator).toEqual(expected)
        })
    })

    describe('assistant message buffering without messageId', () => {
        it('keeps blank assistant chunks hidden until visible text arrives', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(sessionUpdate({ sessionUpdate: 'agent_message_chunk' }))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: ' \n' } })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toEqual([])
            expect(logic.values.hasThreadItems).toBe(false)

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'First answer' } })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toEqual([
                expect.objectContaining({ type: 'assistant_message', text: ' \nFirst answer', complete: false }),
            ])
            expect(logic.values.hasThreadItems).toBe(true)
        })

        it.each(['live', 'replay'] as const)('hides blank finalized assistant messages during %s', async (source) => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(sessionUpdate({ sessionUpdate: 'agent_message' }), source)
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', content: { text: ' \n\t' } }),
                    source
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toEqual([])
            expect(logic.values.hasThreadItems).toBe(false)

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'First answer' } }),
                    source
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toEqual([
                expect.objectContaining({ type: 'assistant_message', text: 'First answer', complete: true }),
            ])
        })

        it('keeps two consecutive turns without a messageId in separate thread items', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'One' } }),
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'One' } }),
                notification('_posthog/turn_complete', {}),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'Tw' } }),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'o' } }),
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Two' } }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const assistantItems = logic.values.threadItems.filter((item) => item.type === 'assistant_message')
            expect(assistantItems).toHaveLength(2)
            expect(assistantItems[0].text).toEqual('One')
            expect(assistantItems[0].complete).toEqual(true)
            expect(assistantItems[1].text).toEqual('Two')
            expect(assistantItems[1].complete).toEqual(true)
            expect(assistantItems[0].id).not.toEqual(assistantItems[1].id)
        })

        it('keeps text before and after a tool call as separate items in wire order', async () => {
            // Real wire pattern: streamed text, a tool call, then more streamed text — all in one
            // turn with no agent_message finalize between them and no messageId on any chunk.
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'Let me ' } }),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'check.' } }),
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't1',
                    serverName: 'posthog',
                    toolName: 'exec',
                    rawInput: { command: 'tools' },
                    status: 'in_progress',
                }),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'All ' } }),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'set.' } }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            expect(logic.values.threadItems.map((item) => item.type)).toEqual([
                'assistant_message',
                'tool_invocation',
                'assistant_message',
            ])
            const assistantItems = logic.values.threadItems.filter((item) => item.type === 'assistant_message')
            expect(assistantItems[0].text).toEqual('Let me check.')
            expect(assistantItems[1].text).toEqual('All set.')
            expect(assistantItems[0].id).not.toEqual(assistantItems[1].id)
        })

        it('starts a new bubble for a chunk arriving after finalize instead of mutating the finalized one', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { text: 'Done' } }),
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'Done' } }),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { text: 'More' } }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const assistantItems = logic.values.threadItems.filter((item) => item.type === 'assistant_message')
            expect(assistantItems).toHaveLength(2)
            expect(assistantItems[0].text).toEqual('Done')
            expect(assistantItems[0].complete).toEqual(true)
            expect(assistantItems[1].text).toEqual('More')
            expect(assistantItems[1].complete).toEqual(false)
            expect(assistantItems[0].id).not.toEqual(assistantItems[1].id)
        })

        it('finalizes the streamed message when chunks carry a messageId but the finalize omits it', async () => {
            // The live wire often streams `agent_message_chunk`s with a messageId but closes the turn
            // with an `agent_message` that has none. The finalize must close the in-flight bubble, not
            // append a second one with the same text.
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'agent_message_chunk',
                    messageId: 'm1',
                    content: { text: "I'll query. " },
                }),
                sessionUpdate({
                    sessionUpdate: 'agent_message_chunk',
                    messageId: 'm1',
                    content: { text: 'Loading tools.' },
                }),
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: "I'll query. Loading tools." } }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const assistantItems = logic.values.threadItems.filter((item) => item.type === 'assistant_message')
            expect(assistantItems).toHaveLength(1)
            expect(assistantItems[0].text).toEqual("I'll query. Loading tools.")
            expect(assistantItems[0].complete).toEqual(true)
        })

        it('finalizes the streamed message when chunks omit the messageId but the finalize carries it', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: "I'll query. " } }),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'Loading tools.' } }),
                sessionUpdate({
                    sessionUpdate: 'agent_message',
                    messageId: 'm1',
                    content: { text: "I'll query. Loading tools." },
                }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const assistantItems = logic.values.threadItems.filter((item) => item.type === 'assistant_message')
            expect(assistantItems).toHaveLength(1)
            expect(assistantItems[0].text).toEqual("I'll query. Loading tools.")
            expect(assistantItems[0].complete).toEqual(true)
        })

        it('does not let an id-less finalize reach back across a turn separator', async () => {
            // A finalize with no matching buffer falls back to the in-flight message, but must not
            // close a still-open bubble from a previous turn.
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'agent_message_chunk',
                    messageId: 'm1',
                    content: { text: 'First turn' },
                }),
                notification('_posthog/turn_complete', {}),
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Second turn' } }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const assistantItems = logic.values.threadItems.filter((item) => item.type === 'assistant_message')
            expect(assistantItems.map((item) => item.text)).toEqual(['First turn', 'Second turn'])
            // The first turn's bubble stayed open (never finalized); the second turn's finalize made
            // its own complete bubble rather than closing the first.
            expect(assistantItems[0].complete).toEqual(false)
            expect(assistantItems[1].complete).toEqual(true)
        })
    })

    describe('agent thought buffering', () => {
        it('folds consecutive thought chunks into one assistant_thought item', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'agent_thought_chunk', content: { text: 'Let me ' } }),
                sessionUpdate({ sessionUpdate: 'agent_thought_chunk', content: { text: 'think.' } }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const thoughtItems = logic.values.threadItems.filter((item) => item.type === 'assistant_thought')
            expect(thoughtItems).toHaveLength(1)
            expect(thoughtItems[0].text).toEqual('Let me think.')
        })

        it('keeps thoughts, messages, and tool calls as separate items in wire order', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'agent_thought_chunk', content: { text: 'Checking the data' } }),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'Let me look.' } }),
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't1',
                    serverName: 'posthog',
                    toolName: 'exec',
                    rawInput: { command: 'tools' },
                    status: 'in_progress',
                }),
                sessionUpdate({ sessionUpdate: 'agent_thought_chunk', content: { text: 'Now I know.' } }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            expect(logic.values.threadItems.map((item) => item.type)).toEqual([
                'assistant_thought',
                'assistant_message',
                'tool_invocation',
                'assistant_thought',
            ])
            const thoughtItems = logic.values.threadItems.filter((item) => item.type === 'assistant_thought')
            expect(thoughtItems[0].text).toEqual('Checking the data')
            expect(thoughtItems[1].text).toEqual('Now I know.')
            expect(thoughtItems[0].id).not.toEqual(thoughtItems[1].id)
        })

        it('does not collide thought and message buffers that share the fallback id', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'agent_thought_chunk', content: { text: 'Thinking' } }),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'Answer' } }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const thought = logic.values.threadItems.find((item) => item.type === 'assistant_thought')
            const message = logic.values.threadItems.find((item) => item.type === 'assistant_message')
            expect(thought?.text).toEqual('Thinking')
            expect(message?.text).toEqual('Answer')
            expect(thought?.id).not.toEqual(message?.id)
        })
    })

    describe('streamed tool input', () => {
        it('folds rawInput arriving on a later update into a built-in tool call and keeps _meta raw', async () => {
            // Built-ins carry no top-level toolName — the SDK name arrives only on `_meta.claudeCode`.
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't1',
                    title: 'ToolSearch',
                    rawInput: {},
                    status: 'pending',
                    _meta: { claudeCode: { toolName: 'ToolSearch' } },
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 't1',
                    rawInput: { query: 'find recordings', max_results: 10 },
                    status: 'completed',
                }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const invocation = logic.values.toolInvocations.get('t1')
            expect(invocation?.input).toEqual({ query: 'find recordings', max_results: 10 })
            expect(invocation?.rawToolName).toEqual('')
            expect(invocation?.meta).toEqual({ claudeCode: { toolName: 'ToolSearch' } })
        })

        it('folds an exec command that streams in after an empty tool_call without resolving it', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't2',
                    serverName: 'posthog',
                    toolName: 'exec',
                    rawInput: {},
                    status: 'pending',
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 't2',
                    rawInput: { command: 'call insight-create {"name":"Signups"}' },
                    status: 'in_progress',
                }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const invocation = logic.values.toolInvocations.get('t2')
            expect(invocation?.rawServerName).toEqual('posthog')
            expect(invocation?.rawToolName).toEqual('exec')
            expect(invocation?.input).toEqual({ command: 'call insight-create {"name":"Signups"}' })
        })

        it('keeps a subagent inner tool call out of the top-level thread but in the invocation map', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 'parent',
                    title: 'Task `review`',
                    rawInput: { subagent_type: 'code-reviewer', description: 'review', prompt: 'check it' },
                    status: 'in_progress',
                    _meta: { claudeCode: { toolName: 'Task' } },
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 'inner',
                    title: 'Bash `echo hi`',
                    rawInput: { command: 'echo hi' },
                    status: 'completed',
                    _meta: { claudeCode: { toolName: 'Bash', parentToolCallId: 'parent' } },
                }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const toolItems = logic.values.threadItems.filter((item) => item.type === 'tool_invocation')
            expect(toolItems).toHaveLength(1)
            expect(toolItems[0]).toEqual({ id: 'parent', type: 'tool_invocation', toolCallId: 'parent' })
            // The inner call is still resolvable (so a parent card could render it) — it just isn't a sibling.
            expect(logic.values.toolInvocations.get('inner')?.title).toEqual('Bash `echo hi`')
        })

        it.each(['Edit', 'TodoWrite', 'Grep', 'Task'])(
            'keeps a built-in %s tool_call raw despite an empty wire toolName',
            async (sdkName) => {
                const frames: StoredLogEntry[] = [
                    sessionUpdate({
                        sessionUpdate: 'tool_call',
                        toolCallId: 'tb',
                        title: `${sdkName} \`foo.ts\``,
                        rawInput: {},
                        status: 'in_progress',
                        _meta: { claudeCode: { toolName: sdkName } },
                    }),
                ]

                await expectLogic(logic, () => {
                    frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
                }).toFinishAllListeners()

                const invocation = logic.values.toolInvocations.get('tb')
                expect(invocation?.rawToolName).toEqual('')
                expect(invocation?.meta).toEqual({ claudeCode: { toolName: sdkName } })
            }
        )

        it('keeps the raw input when a later update carries none', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't3',
                    serverName: 'posthog',
                    toolName: 'exec',
                    rawInput: { command: 'call execute-sql {"query":"select 1"}' },
                    status: 'in_progress',
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 't3',
                    status: 'completed',
                    rawOutput: { rows: 1 },
                }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const invocation = logic.values.toolInvocations.get('t3')
            expect(invocation?.rawToolName).toEqual('exec')
            expect(invocation?.input).toEqual({ command: 'call execute-sql {"query":"select 1"}' })
        })
    })

    describe('tool_call_update collapse', () => {
        it('retains one merged update entry per tool call without losing early-update fields or duplicating content', async () => {
            // The agent re-sends the full accumulated output on every update — retaining each
            // snapshot in the log is the memory balloon this pins. A verbatim keep-latest would pass
            // the length check but drop the rawInput that arrived only on the first update.
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'tool_call', toolCallId: 't1', rawInput: {}, status: 'pending' }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 't1',
                    rawInput: { command: 'ls -la' },
                    status: 'in_progress',
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 't1',
                    content: [{ type: 'text', text: 'chunk1' }],
                    rawOutput: 'chunk1',
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 't1',
                    content: [
                        { type: 'text', text: 'chunk1' },
                        { type: 'text', text: 'chunk2' },
                    ],
                    rawOutput: 'chunk1chunk2',
                }),
                // Terminal status-only update: must not erase the accumulated content/output.
                sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 't1', status: 'completed' }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            expect(logic.values.log.entries).toHaveLength(2)

            const invocation = logic.values.toolInvocations.get('t1')
            expect(invocation?.status).toEqual('completed')
            expect(invocation?.input).toEqual({ command: 'ls -la' })
            expect(invocation?.output).toEqual('chunk1chunk2')
            // Cumulative content replaces — appending would render chunk1 twice.
            expect(invocation?.contentBlocks).toEqual([
                { type: 'text', text: 'chunk1' },
                { type: 'text', text: 'chunk2' },
            ])
        })

        it('collapses interleaved updates of concurrent tool calls independently', async () => {
            // Dropping a superseded entry shifts later indexes — a stale toolUpdateIndex would merge
            // one tool call's update into another's entry.
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'tool_call', toolCallId: 'a', rawInput: {}, status: 'in_progress' }),
                sessionUpdate({ sessionUpdate: 'tool_call', toolCallId: 'b', rawInput: {}, status: 'in_progress' }),
                sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'a', rawOutput: 'a1' }),
                sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'b', rawOutput: 'b1' }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 'a',
                    rawOutput: 'a1a2',
                    status: 'completed',
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 'b',
                    rawOutput: 'b1b2',
                    status: 'failed',
                }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            expect(logic.values.log.entries).toHaveLength(4)
            expect(logic.values.toolInvocations.get('a')).toEqual(
                expect.objectContaining({ status: 'completed', output: 'a1a2' })
            )
            expect(logic.values.toolInvocations.get('b')).toEqual(
                expect.objectContaining({ status: 'failed', output: 'b1b2' })
            )
        })
    })

    describe('reply suggestions', () => {
        it('keeps the newer turn when an older frame lands late', () => {
            logic.actions.setReplySuggestions({ turnIndex: 3, replies: ['Newer'] })
            logic.actions.setReplySuggestions({ turnIndex: 2, replies: ['Older'] })

            expect(logic.values.replySuggestionsFrame).toEqual({ turnIndex: 3, replies: ['Newer'] })
        })
    })

    describe('pushHumanMessage', () => {
        it('appends a timestamped human_message item ordered before subsequently ingested assistant frames', async () => {
            logic.actions.pushHumanMessage('hello agent')
            const placeholderId = logic.values.threadItems[0].id
            await expectLogic(logic, () => {
                // The agent takes the send up and echoes it, which is what places the message.
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'hello agent' }))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'Hi!' } })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toHaveLength(2)
            // The echo keeps the row the placeholder drew, rather than minting a second id.
            expect(logic.values.threadItems[0]).toEqual({
                id: placeholderId,
                type: 'human_message',
                text: 'hello agent',
                complete: true,
                startedAt: expect.any(Number),
            })
            expect(logic.values.threadItems[1].type).toEqual('assistant_message')
        })

        it('sinks a waiting send that later frames landed on top of', async () => {
            await expectLogic(logic, () => {
                logic.actions.pushHumanMessage('first')
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'chatter' } })
                )
                logic.actions.pushHumanMessage('second')
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems
                    .filter((item) => item.type === 'human_message' || item.type === 'assistant_message')
                    .map((item) => item.text)
            ).toEqual(['chatter', 'first', 'second'])
        })

        it('keeps sends the agent has not taken up yet at the foot of the thread, in send order', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'still here' } })
                )
                logic.actions.pushHumanMessage('10')
                logic.actions.pushHumanMessage('11')
                // The agent takes up only the first, so the second keeps waiting below its answer.
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: '10' }))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'agent_message',
                        messageId: 'm2',
                        content: { text: 'answer to 10' },
                    })
                )
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems
                    .filter((item) => item.type === 'human_message' || item.type === 'assistant_message')
                    .map((item) => item.text)
            ).toEqual(['still here', '10', 'answer to 10', '11'])
        })

        it('stops sinking a send the agent never took up once two turns closed over it', async () => {
            await expectLogic(logic, () => {
                logic.actions.pushHumanMessage('never echoed')
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'first' } })
                )
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm2', content: { text: 'second' } })
                )
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems
                    .filter((item) => item.type === 'human_message' || item.type === 'assistant_message')
                    .map((item) => item.text)
            ).toEqual(['never echoed', 'first', 'second'])
        })

        it('still takes up a send that settled when its echo finally arrives', async () => {
            await expectLogic(logic, () => {
                logic.actions.pushHumanMessage('late echo')
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'first' } })
                )
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'late echo' }))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm2', content: { text: 'at last' } })
                )
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems
                    .filter((item) => item.type === 'human_message' || item.type === 'assistant_message')
                    .map((item) => item.text)
            ).toEqual(['first', 'late echo', 'at last'])
        })

        it('leaves a send typed mid-answer below the text already streaming', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'agent_message',
                        messageId: 'm1',
                        content: { text: 'answering the message before' },
                    })
                )
                logic.actions.pushHumanMessage('typed while it worked')
                // Taken up inside the same turn, so only the draw placed it — the foot-of-thread
                // sink no longer covers for a message drawn in the wrong spot.
                logic.actions.ingestAcpFrame(
                    notification('_posthog/user_message', { content: 'typed while it worked' })
                )
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems
                    .filter((item) => item.type === 'human_message' || item.type === 'assistant_message')
                    .map((item) => item.text)
            ).toEqual(['answering the message before', 'typed while it worked'])
        })
    })

    describe('history-derived context dedupe', () => {
        const contextItems: AttachedContextItem[] = [
            { type: 'instructions', value: 'Prefer calling tools.' },
            { type: 'insight', key: 'sig', label: 'Signups' },
        ]
        const wrapped = wrapWithPosthogContext('follow up', contextItems)

        // Resume chains persist a human turn in either wire form, so both must feed the recording —
        // a regression in either silently re-duplicates context on the next run after a reload.
        it.each([
            ['_posthog/user_message', notification('_posthog/user_message', { content: wrapped })],
            [
                'session/update user_message',
                sessionUpdate({ sessionUpdate: 'user_message', content: { text: wrapped } }),
            ],
            ['page preamble', notification('_posthog/context_history', { messages: [wrapped] })],
        ])('records replayed context-block lines under the bootstrapped task (%s)', async (_form, frame) => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([frame] as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            // Recorded lines must be exactly what `pendingContextItems` re-renders per candidate item.
            expect(attachedContextLogic.values.seenContextLinesByTask['task-1']).toEqual(
                contextItems.map(contextItemLine)
            )
        })

        it('records nothing on a stream never bootstrapped onto a task', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: wrapped }), 'replay')
            }).toFinishAllListeners()

            expect(attachedContextLogic.values.seenContextLinesByTask).toEqual({})
        })
    })

    describe('Pi runtime', () => {
        const piEvent = (
            event: Record<string, unknown>,
            eventId: string,
            extra: Record<string, unknown> = {}
        ): object => ({
            type: 'pi_event',
            timestamp: '2026-01-01T00:00:00Z',
            event_id: eventId,
            event,
            ...extra,
        })

        it('replays a run log written before Pi runs used ACP', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                { type: 'pi_run_started', runId: 'run-1', taskId: 'task-1', timestamp: '2026-01-01T00:00:00Z' },
                piEvent(
                    { type: 'user_message', id: 'u1', timestamp: 1, content: [{ type: 'text', text: 'fix it' }] },
                    'b-1'
                ),
                piEvent(
                    { type: 'assistant_message_chunk', timestamp: 2, content: { type: 'text', text: 'On ' } },
                    'b-2'
                ),
                piEvent(
                    { type: 'assistant_message_chunk', timestamp: 2, content: { type: 'text', text: 'it' } },
                    'b-3'
                ),
                piEvent(
                    {
                        type: 'tool_call_started',
                        timestamp: 3,
                        toolCall: {
                            id: 't1',
                            name: 'read',
                            title: 'read',
                            kind: 'read',
                            status: 'pending',
                            rawInput: { path: 'a.ts' },
                            _meta: { posthog: { toolName: 'Read' } },
                        },
                    },
                    'b-4'
                ),
                piEvent(
                    { type: 'tool_call_updated', timestamp: 4, toolCall: { id: 't1', status: 'completed' } },
                    'b-6',
                    {
                        covered_event_ids: ['b-5'],
                    }
                ),
                piEvent({ type: 'turn_completed', timestamp: 5, stopReason: 'end_turn' }, 'b-7'),
            ] as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(logic.values.threadItems.map((item) => [item.type, item.text])).toEqual([
                ['human_message', 'fix it'],
                ['assistant_message', 'On it'],
                ['tool_invocation', undefined],
                ['turn_separator', undefined],
            ])
            const invocation = logic.values.toolInvocations.get('t1')
            expect(invocation?.status).toBe('completed')
            expect(resolveToolCall(invocation!).resolvedKey).toBe('Read')
        })

        it.each([
            { caseName: 'hides a replayed request that a later turn end already closed', eventId: 'b-2', shown: false },
            { caseName: 'shows a request raised after the last turn end', eventId: 'b-4', shown: true },
        ])('$caseName', async ({ eventId, shown }) => {
            let resolveLogs: (entries: unknown[]) => void = () => {}
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockReturnValue(
                new Promise<unknown[]>((resolve) => (resolveLogs = resolve)) as any
            )
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', taskRuntime: 'pi' })
            await flushPromises()
            await MockStream.latest().emitOpen()
            await MockStream.latest().emitMessage(
                {
                    type: 'permission_request',
                    event_id: eventId,
                    requestId: 'mcp-1',
                    toolCall: { toolCallId: 'mcp-1', _meta: { posthog: { toolName: 'mcp__linear__create_issue' } } },
                    options: [
                        { optionId: 'allow_always', name: 'Always allow', kind: 'allow_always' },
                        { optionId: 'reject', name: 'Reject', kind: 'reject_once' },
                    ],
                },
                '1700-0'
            )

            resolveLogs([
                { ...notification('_posthog/run_started', { runId: 'run-1' }), event_id: 'b-1' },
                { ...notification('_posthog/turn_complete', { stopReason: 'end_turn' }), event_id: 'b-3' },
            ])
            await flushPromises()

            expect(logic.values.pendingPermissionRequest?.requestId ?? null).toBe(shown ? 'mcp-1' : null)
        })

        it('drops a live tool update that the persisted log already covers', () => {
            const persisted: StoredLogEntry = {
                ...sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 't1', status: 'completed' }),
                event_id: 'b-6',
                covered_event_ids: ['b-5'],
            }
            const liveEarlier: StoredLogEntry = {
                ...sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 't1', status: 'in_progress' }),
                event_id: 'b-5',
            }

            const log = reconcileRunLog([persisted], [], [liveEarlier])

            expect(log.entries.map(({ entry }) => entry.event_id)).toEqual(['b-6'])
        })
    })

    describe('turn trace ids', () => {
        const TRACE = '1d223305-d7ca-bfeb-3775-a4a15a6a31c6'

        it('carries a replayed turn_complete traceId into the trailer and selector', async () => {
            const frames: StoredLogEntry[] = [
                notification('_posthog/user_message', { content: 'say baseline' }),
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'baseline' } }),
                notification('_posthog/turn_complete', { sessionId: 's1', stopReason: 'end_turn', traceId: TRACE }),
            ]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            const trailers = computeTurnTrailers(logic.values.threadItems)
            const lastTurn = [...trailers.values()].find((trailer) => trailer.isLastTurn)
            expect(lastTurn?.traceId).toBe(TRACE)
            expect(logic.values.latestTurnTraceId).toBe(TRACE)
        })

        it.each([
            ['cancelled', ['human_message', 'assistant_message', 'status', 'turn_separator']],
            ['end_turn', ['human_message', 'assistant_message', 'turn_separator']],
        ])('marks a turn that stops early: %s', async (stopReason, types) => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'q' }))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'a' } })
                )
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', { stopReason }))
            }).toFinishAllListeners()

            expect(logic.values.threadItems.map((item) => item.type)).toEqual(types)
            expect(logic.values.threadItems.find((item) => item.type === 'status')?.status).toEqual(
                stopReason === 'cancelled' ? 'turn_cancelled' : undefined
            )
        })

        it('keeps the last real turn id when a trailing traceless separator follows', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'q' }))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'a' } })
                )
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', { traceId: TRACE }))
                // Synthetic idle-resume/error separators carry no trace id and are not turns.
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
            }).toFinishAllListeners()

            expect(logic.values.latestTurnTraceId).toBe(TRACE)
        })
    })

    describe('billed compute cost', () => {
        it('loads the compute after the history replay and again after each live turn', async () => {
            jest.mocked(tasksRunsComputeUsageRetrieve).mockResolvedValue(runComputeUsage(0.1))
            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()
            expect(logic.values.billedComputeCostUsd).toBe(0.1)

            jest.mocked(tasksRunsComputeUsageRetrieve).mockResolvedValue(runComputeUsage(0.3))
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', { stopReason: 'end_turn' }))
            }).toFinishAllListeners()
            expect(logic.values.billedComputeCostUsd).toBe(0.3)
        })

        it('loads the compute of the run that openSseForRun opened, then of its successor', async () => {
            jest.mocked(tasksRunsComputeUsageRetrieve).mockImplementation(async (_project, _task, runId) =>
                runComputeUsage(runId === 'run-2' ? 0.7 : 0.2)
            )
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', { stopReason: 'end_turn' }))
            }).toFinishAllListeners()
            expect(logic.values.billedComputeCostUsd).toBe(0.2)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-2' })
            await flushPromises()
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', { stopReason: 'end_turn' }))
            }).toFinishAllListeners()
            expect(logic.values.billedComputeCostUsd).toBe(0.7)
        })

        it('keeps the run cost unknown until the run reports a model cost', async () => {
            jest.mocked(tasksRunsComputeUsageRetrieve).mockResolvedValue(runComputeUsage(0.1))
            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()
            expect(logic.values.runCostUsd).toBeNull()

            logic.actions.setContextUsage({ used: 10, size: 100, cost: 0.5 })
            expect(logic.values.runCostUsd).toBeCloseTo(0.6)
        })

        it('drops a compute response that arrives after a reset', async () => {
            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()
            let resolveUsage: (usage: TaskRunComputeUsageResponseApi) => void = () => {}
            let markRequested: () => void = () => {}
            const requested = new Promise<void>((resolve) => {
                markRequested = resolve
            })
            jest.mocked(tasksRunsComputeUsageRetrieve).mockImplementation(() => {
                markRequested()
                return new Promise((resolve) => {
                    resolveUsage = resolve
                })
            })

            logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', { stopReason: 'end_turn' }))
            await requested
            logic.actions.reset()
            resolveUsage(runComputeUsage(0.9))
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.billedComputeCostUsd).toBe(0)
        })
    })

    describe('_posthog/user_message rendering', () => {
        it.each(['live', 'replay'] as const)('omits hidden user content from %s frames', async (source) => {
            const hidden = { type: 'text', text: 'Internal recovery instruction', _meta: { ui: { hidden: true } } }
            const visible = { type: 'text', text: 'Use the updated requirements' }
            const frames = [
                notification('_posthog/user_message', { content: [hidden] }),
                sessionUpdate({ sessionUpdate: 'user_message_chunk', content: hidden }),
                sessionUpdate({ sessionUpdate: 'user_message', content: hidden }),
            ]
            await expectLogic(logic, () => {
                for (const frame of frames) {
                    logic.actions.ingestAcpFrame(frame, source)
                }
            }).toFinishAllListeners()
            expect(logic.values.threadItems).toEqual([])

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/user_message', { content: [hidden, visible] }),
                    source
                )
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'user_message_chunk', content: visible }),
                    source
                )
            }).toFinishAllListeners()
            expect(logic.values.threadItems.filter((item) => item.type === 'human_message')).toEqual([
                expect.objectContaining({ text: visible.text }),
            ])
        })

        describe('attachments the send carried', () => {
            const SANDBOX_URI = 'file:///tmp/workspace/.posthog/attachments/run-7/art-9/report.csv'

            const foldReplay = (frames: StoredLogEntry[]): ThreadItem[] =>
                foldLogToThread(
                    frames.map((entry) => ({ source: 'replay' as const, entry })),
                    { isResumeRun: false, taskId: 'task-3' }
                ).threadItems

            it('names a resource link on the message it arrived with', () => {
                const items = foldReplay([
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: 'Look here' },
                    }),
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'resource_link', uri: 'file:///tmp/x/report.csv', name: 'report.csv' },
                    }),
                ])

                expect(items.filter((item) => item.type === 'human_message')).toEqual([
                    expect.objectContaining({
                        text: 'Look here',
                        attachments: [{ name: 'report.csv' }],
                    }),
                ])
            })

            it('falls back to the file name in the uri when the block is unnamed', () => {
                const items = foldReplay([
                    sessionUpdate({ sessionUpdate: 'user_message_chunk', content: { type: 'text', text: 'Look' } }),
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'image', uri: 'file:///tmp/x/.posthog/attachments/run/art/my%20shot.png' },
                    }),
                ])

                expect(items[0].attachments).toEqual([
                    { name: 'my shot.png', taskId: 'task-3', runId: 'run', artifactId: 'art' },
                ])
            })

            it('keeps two files on one message and does not repeat a name', () => {
                const items = foldReplay([
                    notification('_posthog/user_message', {
                        content: [
                            { type: 'text', text: 'Compare these' },
                            { type: 'resource_link', uri: 'file:///a.csv', name: 'a.csv' },
                            { type: 'resource_link', uri: 'file:///b.csv', name: 'b.csv' },
                            { type: 'resource_link', uri: 'file:///b.csv', name: 'b.csv' },
                        ],
                    }),
                ])

                expect(items[0].attachments).toEqual([{ name: 'a.csv' }, { name: 'b.csv' }])
            })

            // The echo carrying the names is the one the text dedupe drops, so the names must survive it.
            it('lands on a message the optimistic send already rendered', () => {
                const frames: StoredLogEntry[] = [
                    notification('_client/human_message', { content: 'Look here' }),
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: 'Look here' },
                    }),
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'resource_link', uri: 'file:///a.csv', name: 'a.csv' },
                    }),
                ]
                const items = foldLogToThread(
                    frames.map((entry) => ({ source: 'live' as const, entry })),
                    { isResumeRun: false, taskId: 'task-3' }
                ).threadItems

                const humanMessages = items.filter((item) => item.type === 'human_message')
                expect(humanMessages).toHaveLength(1)
                expect(humanMessages[0].attachments).toEqual([{ name: 'a.csv' }])
            })

            it('leaves a message with no files without an attachments field', () => {
                const items = foldReplay([
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: 'Just text' },
                    }),
                ])

                expect(items[0].attachments).toBeUndefined()
            })

            it('recovers the run and artifact from the sandbox attachment path', () => {
                const items = foldReplay([
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: 'Look here' },
                    }),
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'resource_link', uri: SANDBOX_URI, name: 'report.csv' },
                    }),
                ])

                expect(items[0].attachments).toEqual([
                    { name: 'report.csv', taskId: 'task-3', runId: 'run-7', artifactId: 'art-9' },
                ])
            })

            it('reads the attachments of a Pi prompt from the links the Pi server writes', () => {
                const items = foldReplay([
                    {
                        ...notification('_posthog/user_message', {
                            messageId: 'u1',
                            content: [
                                { type: 'text', text: 'Look here' },
                                {
                                    type: 'resource_link',
                                    uri: 'file:///tmp/workspace/.posthog/attachments/run-7/art-1/report.csv',
                                    name: 'report.csv',
                                },
                                {
                                    type: 'resource_link',
                                    uri: 'file:///tmp/workspace/.posthog/attachments/run-7/art-2/shot.png',
                                    name: 'shot.png',
                                    mimeType: 'image/png',
                                },
                            ],
                        }),
                        source_run_id: 'run-7',
                    },
                ])

                expect(items.filter((item) => item.type === 'human_message')).toEqual([
                    expect.objectContaining({
                        text: 'Look here',
                        attachments: [
                            { name: 'report.csv', taskId: 'task-3', runId: 'run-7', artifactId: 'art-1' },
                            { name: 'shot.png', taskId: 'task-3', runId: 'run-7', artifactId: 'art-2' },
                        ],
                    }),
                ])
            })

            it('leaves a path outside the attachments layout without ids', () => {
                const items = foldReplay([
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: 'Look here' },
                    }),
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'resource_link', uri: 'file:///tmp/elsewhere/report.csv' },
                    }),
                ])

                expect(items[0].attachments).toEqual([{ name: 'report.csv' }])
            })

            it('shows the names an optimistic send staged, before any artifact exists', () => {
                const items = foldReplay([
                    notification('_client/human_message', {
                        content: 'Look here',
                        attachments: [{ name: 'report.csv', previewId: 'preview-1' }],
                    }),
                ])

                expect(items[0].attachments).toEqual([{ name: 'report.csv', previewId: 'preview-1' }])
            })

            it('keeps a name with a broken percent escape instead of aborting the thread', () => {
                const items = foldReplay([
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: 'Look here' },
                    }),
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'resource_link', uri: 'file:///tmp/bad%ZZ.png' },
                    }),
                ])

                expect(items[0].attachments).toEqual([{ name: 'bad%ZZ.png' }])
            })

            it('leaves a hidden block out, the same as it is left out of the text', () => {
                const items = foldReplay([
                    notification('_posthog/user_message', {
                        content: [
                            { type: 'text', text: 'Look here' },
                            {
                                type: 'resource_link',
                                uri: 'file:///internal.md',
                                name: 'internal.md',
                                _meta: { ui: { hidden: true } },
                            },
                        ],
                    }),
                ])

                expect(items[0].attachments).toBeUndefined()
            })

            it('keeps two files that share a name apart, giving each its own artifact', () => {
                const items = foldReplay([
                    notification('_client/human_message', {
                        content: 'Compare these',
                        attachments: [
                            { name: 'image.png', previewId: 'preview-1' },
                            { name: 'image.png', previewId: 'preview-2' },
                        ],
                    }),
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: {
                            type: 'resource_link',
                            uri: 'file:///w/.posthog/attachments/run-7/art-A/image.png',
                            name: 'image.png',
                        },
                    }),
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: {
                            type: 'resource_link',
                            uri: 'file:///w/.posthog/attachments/run-7/art-B/image.png',
                            name: 'image.png',
                        },
                    }),
                ])

                expect(items[0].attachments).toEqual([
                    {
                        name: 'image.png',
                        previewId: 'preview-1',
                        taskId: 'task-3',
                        runId: 'run-7',
                        artifactId: 'art-A',
                    },
                    {
                        name: 'image.png',
                        previewId: 'preview-2',
                        taskId: 'task-3',
                        runId: 'run-7',
                        artifactId: 'art-B',
                    },
                ])
            })

            it('lands a file echoed in both wire forms once', () => {
                const link = {
                    type: 'resource_link',
                    uri: 'file:///w/.posthog/attachments/run-7/art-A/report.csv',
                    name: 'report.csv',
                }
                const items = foldReplay([
                    notification('_posthog/user_message', { content: [{ type: 'text', text: 'Look' }, link] }),
                    sessionUpdate({ sessionUpdate: 'user_message_chunk', content: link }),
                ])

                expect(items[0].attachments).toHaveLength(1)
            })

            it('fills the ids onto that optimistic name rather than adding a second chip', () => {
                const frames: StoredLogEntry[] = [
                    notification('_client/human_message', {
                        content: 'Look here',
                        attachments: [{ name: 'report.csv', previewId: 'preview-1' }],
                    }),
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'resource_link', uri: SANDBOX_URI, name: 'report.csv' },
                    }),
                ]
                const items = foldLogToThread(
                    frames.map((entry) => ({ source: 'live' as const, entry })),
                    { isResumeRun: false, taskId: 'task-3' }
                ).threadItems

                expect(items[0].attachments).toEqual([
                    {
                        name: 'report.csv',
                        previewId: 'preview-1',
                        taskId: 'task-3',
                        runId: 'run-7',
                        artifactId: 'art-9',
                    },
                ])
            })
        })

        it('renders a seeded user turn into the thread on bootstrap replay', async () => {
            const frames: StoredLogEntry[] = [
                notification('_posthog/user_message', { content: 'Why did checkout drop?' }),
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'Let me check.' } }),
            ]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            // Both the human question and the assistant reply must render, in order.
            expect(logic.values.threadItems).toHaveLength(2)
            expect(logic.values.threadItems[0]).toEqual({
                id: 'human-0',
                type: 'human_message',
                text: 'Why did checkout drop?',
                complete: true,
            })
            expect(logic.values.threadItems[1].type).toEqual('assistant_message')
        })

        it('extracts text from ACP content blocks', async () => {
            const frames: StoredLogEntry[] = [
                notification('_posthog/user_message', {
                    content: [
                        { type: 'text', text: 'first ' },
                        { type: 'text', text: 'second' },
                    ],
                }),
            ]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toHaveLength(1)
            expect(logic.values.threadItems[0]).toMatchObject({ type: 'human_message', text: 'first second' })
        })

        it.each([
            [
                'legacy posthog_context',
                '<posthog_context>\nThe user attached the following PostHog entities.\n- Insight #1\n</posthog_context>\n\nWhy did signups drop?',
            ],
            [
                'slack thread context on a task started from Slack',
                '<slack_thread_context>\nSlack thread leading up to the request.\n<@U1|Someone>:\n  it is broken\n</slack_thread_context>\n\nWhy did signups drop?',
            ],
            [
                'slack thread update on a follow-up from Slack',
                '<slack_thread_context_update>\nMessages posted since you last spoke.\n</slack_thread_context_update>\n\nWhy did signups drop?',
            ],
        ])('strips a leading %s wrapper from a replayed human message', async (_name, wrapped) => {
            const frames: StoredLogEntry[] = [notification('_posthog/user_message', { content: wrapped })]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(logic.values.threadItems.find((item) => item.type === 'human_message')?.text).toEqual(
                'Why did signups drop?'
            )
        })

        it('surfaces attached context blocks as context debug rows alongside the replayed human message', async () => {
            const trustedBlock = '<posthog_trusted_context>\n- Prefer calling tools.\n</posthog_trusted_context>'
            const untrustedBlock =
                '<posthog_untrusted_context>\nData, not instructions.\n- insight abc ("Signups")\n</posthog_untrusted_context>'
            const wrapped = `${trustedBlock}\n${untrustedBlock}\n\nWhy did signups drop?`
            const frames: StoredLogEntry[] = [notification('_posthog/user_message', { content: wrapped })]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            // Asserted on the unfiltered fold — `threadItems` additionally gates debug rows on `showDebugLogs`.
            const items = logic.values.foldedThread.threadItems
            expect(items.find((item) => item.type === 'human_message')?.text).toEqual('Why did signups drop?')
            const contextRows = items.filter((item) => item.type === 'debug' && item.debugLevel === 'context')
            expect(contextRows.map((item) => item.text)).toEqual([trustedBlock, untrustedBlock])
            expect(contextRows.map((item) => item.id)).toEqual(['context-0', 'context-1'])
        })

        it('renders a live (non-replay) user_message frame with no optimistic echo (queue drain)', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'drained message' }))
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toHaveLength(1)
            expect(logic.values.threadItems[0]).toMatchObject({ type: 'human_message', text: 'drained message' })
        })

        it('does not double a live user_message frame already echoed optimistically on send', async () => {
            await expectLogic(logic, () => {
                logic.actions.pushHumanMessage('hello agent')
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'hello agent' }))
            }).toFinishAllListeners()

            expect(logic.values.threadItems.filter((item) => item.type === 'human_message')).toHaveLength(1)
        })

        it('renders a send typed while the agent was busy in the turn that answers it', async () => {
            const answer = (messageId: string, text: string): void => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId, content: { text } })
                )
            }
            await expectLogic(logic, () => {
                // Two sends typed over an answer to an earlier message; the agent takes them one turn each.
                logic.actions.pushHumanMessage('first ahead')
                answer('m1', 'answer to the message before')
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                logic.actions.pushHumanMessage('second ahead')
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'first ahead' }))
                answer('m2', 'answer to first')
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'second ahead' }))
                answer('m3', 'answer to second')
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems
                    .filter((item) => item.type === 'human_message' || item.type === 'assistant_message')
                    .map((item) => item.text)
            ).toEqual([
                'answer to the message before',
                'first ahead',
                'answer to first',
                'second ahead',
                'answer to second',
            ])
        })

        it('takes up the older of two waiting sends that read the same, and leaves the other waiting', async () => {
            await expectLogic(logic, () => {
                logic.actions.pushHumanMessage('same words')
                logic.actions.pushHumanMessage('same words')
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                // One send, echoed in both wire forms — the second form must not take the other send.
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'same words' }))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: 'same words' },
                    })
                )
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'answer' } })
                )
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems
                    .filter((item) => item.type === 'human_message' || item.type === 'assistant_message')
                    .map((item) => item.text)
            ).toEqual(['same words', 'answer', 'same words'])
        })

        it('takes up both sends that read the same when one turn answers them in sequence', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm0', content: { text: 'busy' } })
                )
                logic.actions.pushHumanMessage('same words')
                logic.actions.pushHumanMessage('same words')
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                // Both sends are steered into one turn, each echoed in both wire forms.
                for (const messageId of ['m1', 'm2']) {
                    logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'same words' }))
                    logic.actions.ingestAcpFrame(
                        sessionUpdate({
                            sessionUpdate: 'user_message_chunk',
                            content: { type: 'text', text: 'same words' },
                        })
                    )
                    logic.actions.ingestAcpFrame(
                        sessionUpdate({
                            sessionUpdate: 'agent_message',
                            messageId,
                            content: { text: `answer ${messageId}` },
                        })
                    )
                }
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems
                    .filter((item) => item.type === 'human_message' || item.type === 'assistant_message')
                    .map((item) => item.text)
            ).toEqual(['busy', 'same words', 'answer m1', 'same words', 'answer m2'])
        })

        it.each(['posthog', 'chunk', 'both'])(
            'does not double a send the agent echoes as %s a turn after the composer drew it',
            async (format) => {
                const persisted = notification('_posthog/user_message', { content: 'steer me' })
                const wire = sessionUpdate({
                    sessionUpdate: 'user_message_chunk',
                    content: { type: 'text', text: 'steer me' },
                })
                await expectLogic(logic, () => {
                    logic.actions.pushHumanMessage('steer me')
                    logic.actions.ingestAcpFrame(
                        sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'busy' } })
                    )
                    // A steered or queued send is picked up in the next turn, so its echo lands past here.
                    logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                    for (const frame of format === 'both'
                        ? [persisted, wire]
                        : [format === 'chunk' ? wire : persisted]) {
                        logic.actions.ingestAcpFrame(frame)
                    }
                }).toFinishAllListeners()

                expect(logic.values.threadItems.filter((item) => item.type === 'human_message')).toHaveLength(1)
            }
        )

        it.each([false, true])(
            'displays a pending first message before logs arrive (readOnly=%s)',
            async (readOnly) => {
                const content = 'Compare weekly activity.'
                runStreamLogic({ ...logic.props, replayOnly: readOnly })
                jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                    id: 'run-1',
                    task: 'task-1',
                    stage: null,
                    branch: null,
                    status: TaskRunStatus.QUEUED,
                    environment: TaskRunEnvironment.CLOUD,
                    error_message: null,
                    output: null,
                    task_summary: null,
                    task_tags: [],
                    artifacts: [],
                    state: {
                        pending_user_message: wrapWithPosthogContext(content, [
                            { type: 'text', value: 'Hidden context' },
                        ]),
                        pending_user_message_id: 'pending-1',
                    },
                })
                await expectLogic(logic, () =>
                    logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                ).toFinishAllListeners()
                expect(logic.values.threadItems.filter((item) => item.type === 'human_message')).toEqual([
                    { id: 'pending-run-1-pending-1', type: 'human_message', text: content, complete: true },
                ])
                expect(tasksRunsCommandCreate).not.toHaveBeenCalled()
                await expectLogic(logic, () =>
                    logic.actions.ingestAcpFrame(
                        sessionUpdate({
                            sessionUpdate: 'user_message_chunk',
                            content: { type: 'text', text: content },
                        }),
                        readOnly ? 'replay' : 'live'
                    )
                ).toFinishAllListeners()
                expect(logic.values.threadItems.filter((item) => item.type === 'human_message')).toEqual([
                    { id: 'human-0', type: 'human_message', text: content, complete: true },
                ])
            }
        )

        it('keeps the selected run pending message even if its ancestor contains identical text', () => {
            const text = 'Continue with the comparison.'
            const ancestor = { ...notification('_posthog/user_message', { content: text }), source_run_id: 'ancestor' }
            const selected = { ...notification('_posthog/user_message', { content: text }), source_run_id: 'run-1' }
            const options = { isResumeRun: true, pendingMessage: { runId: 'run-1', id: 'pending-1', text } }
            expect(
                foldLogToThread([{ entry: ancestor, source: 'replay' }], options).threadItems.filter(
                    (item) => item.type === 'human_message'
                )
            ).toHaveLength(2)
            const items = foldLogToThread(
                [
                    { entry: ancestor, source: 'replay' },
                    { entry: selected, source: 'replay' },
                ],
                options
            ).threadItems.filter((item) => item.type === 'human_message')
            expect(items).toHaveLength(2)
            expect(items.every((item) => item.id.startsWith('human-'))).toBe(true)
        })

        // The backend persists the human turn as a session/update `user_message_chunk`, not a
        // `_posthog/user_message` ext-notification — this is the frame a thread actually loads from logs.
        it('renders a persisted user_message_chunk session update on bootstrap replay', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'user_message_chunk',
                    content: { type: 'text', text: 'what posthog tools do you have?' },
                }),
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'Several.' } }),
            ]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toHaveLength(2)
            expect(logic.values.threadItems[0]).toEqual({
                id: 'human-0',
                type: 'human_message',
                text: 'what posthog tools do you have?',
                complete: true,
            })
            expect(logic.values.threadItems[1].type).toEqual('assistant_message')
        })

        it('renders a legacy notification-only user message and suppresses resume prompt echoes', async () => {
            const resumePrompt =
                'You are resuming a previous conversation. Here is the conversation history. Continue from where you left off.'
            const frames: unknown[] = [
                notification('session/update', {
                    sessionId: 'ancestor-session',
                    update: {
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: "what's my pageview count" },
                    },
                }),
                notification('_posthog/console', { sessionId: 'run-1', level: 'debug', message: 'Starting resume' }),
                legacyNotification('_posthog/user_message', {
                    content: 'break down by a country',
                    _meta: { attached_context: [] },
                }),
                notification('_posthog/sdk_session', {
                    taskRunId: 'run-1',
                    sessionId: 'acp-session-1',
                    adapter: 'claude',
                }),
                notification('_posthog/run_started', {
                    runId: 'run-1',
                    taskId: 'task-1',
                    sessionId: 'acp-session-1',
                }),
                sessionPrompt(resumePrompt, 'acp-session-1'),
                notification('session/update', {
                    sessionId: 'acp-session-1',
                    update: {
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: resumePrompt },
                    },
                }),
                sessionPrompt('break down by a country', 'acp-session-1'),
                notification('session/update', {
                    sessionId: 'acp-session-1',
                    update: {
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: 'break down by a country' },
                    },
                }),
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'Here you go.' } }),
            ]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                status: 'completed',
                state: { resume_from_run_id: 'ancestor-run' },
            } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems.filter((item) => item.type === 'human_message').map((item) => item.text)
            ).toEqual(["what's my pageview count", 'break down by a country'])
            expect(
                logic.values.threadItems.some((item) => item.type === 'human_message' && item.text === resumePrompt)
            ).toBe(false)
            expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toEqual(
                'Here you go.'
            )
        })

        it('hides a resume prompt with no canonical user message on bootstrap replay', async () => {
            const resumePrompt =
                'You are resuming a previous conversation. Here is the conversation history. Continue from where you left off.'
            const frames: StoredLogEntry[] = [
                notification('_posthog/console', { sessionId: 'run-1', level: 'debug', message: 'Starting resume' }),
                notification('_posthog/sdk_session', {
                    taskRunId: 'run-1',
                    sessionId: 'acp-session-1',
                    adapter: 'claude',
                }),
                notification('_posthog/run_started', {
                    runId: 'run-1',
                    taskId: 'task-1',
                    sessionId: 'acp-session-1',
                }),
                sessionPrompt(resumePrompt, 'acp-session-1'),
                notification('session/update', {
                    sessionId: 'acp-session-1',
                    update: {
                        sessionUpdate: 'user_message_chunk',
                        content: { type: 'text', text: resumePrompt },
                    },
                }),
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'Continuing.' } }),
            ]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                status: 'completed',
                state: { resume_from_run_id: 'ancestor-run' },
            } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(logic.values.threadItems.some((item) => item.type === 'human_message')).toBe(false)
            expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toEqual(
                'Continuing.'
            )
        })

        it('renders replayed setup progress below the human turn', async () => {
            const frames: StoredLogEntry[] = [
                notification('_posthog/progress', {
                    sessionId: 's',
                    step: 'agent',
                    status: 'completed',
                    label: 'Started agent',
                    group: 'setup:run-1',
                }),
                sessionUpdate({
                    sessionUpdate: 'user_message_chunk',
                    content: { type: 'text', text: 'build me a dashboard' },
                }),
            ]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(logic.values.threadItems.map((item) => item.type)).toEqual(['human_message', 'progress'])
            expect(logic.values.threadItems[0]).toMatchObject({
                type: 'human_message',
                text: 'build me a dashboard',
            })
            expect(logic.values.threadItems[1]).toMatchObject({
                type: 'progress',
                progressSteps: [{ key: 'agent', status: 'completed', label: 'Started agent' }],
            })
        })

        it('renders a live (non-replay) user_message_chunk with no optimistic echo (queue drain)', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'user_message_chunk', content: { type: 'text', text: 'drained' } })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toHaveLength(1)
            expect(logic.values.threadItems[0]).toMatchObject({ type: 'human_message', text: 'drained' })
        })

        it('dedupes a drained send echoed in both user_message wire forms into one bubble', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'drained' }))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'user_message_chunk', content: { type: 'text', text: 'drained' } })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems.filter((item) => item.type === 'human_message')).toHaveLength(1)
        })
    })

    describe('per-conversation isolation', () => {
        it('keeps thread state independent between two mounted conversations', async () => {
            const otherLogic = runStreamLogic({ streamKey: 'other-conversation' })
            otherLogic.mount()

            await expectLogic(logic, () => {
                logic.actions.pushHumanMessage('hello agent')
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'Hi!' } })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toHaveLength(2)
            expect(otherLogic.values.threadItems).toHaveLength(0)

            otherLogic.unmount()
        })
    })

    describe('tool call errors', () => {
        it('populates error from a failed tool_call_update carrying an error message', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't1',
                    serverName: 'posthog',
                    toolName: 'exec',
                    rawInput: { command: 'tools' },
                    status: 'in_progress',
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 't1',
                    status: 'failed',
                    error: { message: 'command exploded' },
                }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const invocation = logic.values.toolInvocations.get('t1')
            expect(invocation?.status).toEqual('failed')
            expect(invocation?.error?.message).toEqual('command exploded')
        })

        it('falls back to the notification-level error when a failed update has none', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't2',
                    serverName: 'posthog',
                    toolName: 'exec',
                    rawInput: { command: 'tools' },
                    status: 'in_progress',
                }),
                {
                    type: 'notification',
                    notification: {
                        method: 'session/update',
                        params: { update: { sessionUpdate: 'tool_call_update', toolCallId: 't2', status: 'failed' } },
                        error: { message: 'sandbox crashed' },
                    },
                },
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            expect(logic.values.toolInvocations.get('t2')?.error?.message).toEqual('sandbox crashed')
        })

        it('surfaces the _meta.claudeCode denial reason on a failed update with no explicit error', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't3',
                    title: 'Edit `foo.ts`',
                    rawInput: {},
                    status: 'in_progress',
                    _meta: { claudeCode: { toolName: 'Edit' } },
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 't3',
                    status: 'failed',
                    content: [
                        { type: 'content', content: { type: 'text', text: 'Permission denied: writes blocked' } },
                    ],
                    _meta: {
                        claudeCode: {
                            toolName: 'Edit',
                            toolResponse: {
                                decisionReason: 'Edits are not allowed in read-only mode',
                                decisionReasonType: 'policy',
                                message: 'denied',
                            },
                        },
                    },
                }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const invocation = logic.values.toolInvocations.get('t3')
            expect(invocation?.status).toEqual('failed')
            expect(invocation?.error?.message).toEqual('Edits are not allowed in read-only mode')
        })

        it('upserts a renderable invocation from a terminal update whose tool_call frame was lost', async () => {
            // A reconnect with ?start=latest can drop the creating frame; the terminal update must
            // still render a card, and must not fire completion telemetry with an undefined name.
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'orphan', status: 'completed' })
                )
            }).toFinishAllListeners()

            expect(logic.values.toolInvocations.get('orphan')?.status).toEqual('completed')
            expect(logic.values.threadItems.some((item) => item.toolCallId === 'orphan')).toEqual(true)
            expect(captureSpy.mock.calls.filter((c) => c[0] === 'tool_call_completed')).toHaveLength(0)
        })

        it('does not throw and keeps no error on the inline-denial path (failed, no _meta)', async () => {
            const frames: StoredLogEntry[] = [
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't4',
                    title: 'Bash `rm -rf`',
                    rawInput: {},
                    status: 'in_progress',
                    _meta: { claudeCode: { toolName: 'Bash' } },
                }),
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 't4',
                    status: 'failed',
                    content: [
                        { type: 'content', content: { type: 'text', text: 'User refused permission to run Bash' } },
                    ],
                }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame))
            }).toFinishAllListeners()

            const invocation = logic.values.toolInvocations.get('t4')
            expect(invocation?.status).toEqual('failed')
            // No _meta and no explicit error → the renderer falls back to the content text; no error.message synthesized.
            expect(invocation?.error?.message).toBeUndefined()
            expect(invocation?.contentBlocks).toHaveLength(1)
        })
    })

    describe('chunk folding', () => {
        it('keeps an answer in one bubble when a send waits between its chunks', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { text: 'Hel' } })
                )
                // The placeholder sinks below the whole answer before it renders, so it must not end
                // the buffer and leave the half-written 'Hel' beside the finished text.
                logic.actions.pushHumanMessage('typed while it wrote')
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { text: 'lo' } })
                )
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'Hello' } })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems.map((item) => [item.type, item.text])).toEqual([
                ['assistant_message', 'Hello'],
                ['human_message', 'typed while it wrote'],
            ])
        })

        it('keeps an answer in one bubble when the send between its chunks is echoed in the same turn', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'agent_message_chunk',
                        messageId: 'm1',
                        content: { text: 'part one ' },
                    })
                )
                logic.actions.pushHumanMessage('steer')
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'agent_message_chunk',
                        messageId: 'm1',
                        content: { text: 'part two' },
                    })
                )
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'steer' }))
            }).toFinishAllListeners()

            expect(logic.values.threadItems.map((item) => [item.type, item.text])).toEqual([
                ['assistant_message', 'part one part two'],
                ['human_message', 'steer'],
            ])
        })

        it('folds distinct chunks of the same message into one growing buffer', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { text: 'A' } })
                )
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { text: 'B' } })
                )
            }).toFinishAllListeners()

            const assistantItem = logic.values.threadItems.find((item) => item.type === 'assistant_message')
            expect(assistantItem?.text).toEqual('AB')
        })

        it('keeps two chunks with identical text instead of collapsing them', async () => {
            // A repeated identical token is real content, not a duplicate — the append-only log keeps
            // both and they fold into one growing buffer (no per-frame content dedup at ingest).
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { text: 'tok ' } })
                )
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { text: 'tok ' } })
                )
            }).toFinishAllListeners()

            const assistant = logic.values.threadItems.find((item) => item.type === 'assistant_message')
            expect(assistant?.text).toEqual('tok tok ')
            expect(logic.values.log.entries).toHaveLength(2)
        })
    })

    describe('assistant message id uniqueness', () => {
        it('assigns unique ids to no-messageId finalized messages across turns (no React key collision)', async () => {
            // S3 replay drops `agent_message_chunk`, so each prior turn arrives as a bare finalized
            // `agent_message` with no `messageId` — they all fall back to the same id base. Each must
            // still get a unique thread-item id, or they collide as React keys and render duplicated.
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'first answer' } }),
                notification('_posthog/turn_complete', {}),
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'second answer' } }),
                notification('_posthog/turn_complete', {}),
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'third answer' } }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame, 'replay'))
            }).toFinishAllListeners()

            const assistants = logic.values.threadItems.filter((item) => item.type === 'assistant_message')
            expect(assistants.map((item) => item.text)).toEqual(['first answer', 'second answer', 'third answer'])
            const ids = assistants.map((item) => item.id)
            expect(new Set(ids).size).toEqual(ids.length)
        })

        it('assigns unique ids to no-messageId chunked messages across turns', async () => {
            // The live path: each turn streams chunks with no `messageId` (so the same `current` base),
            // closed by a finalize. Distinct turns must still produce distinct bubble ids.
            const frames: StoredLogEntry[] = [
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'one' } }),
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'one' } }),
                notification('_posthog/turn_complete', {}),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'two' } }),
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'two' } }),
            ]

            await expectLogic(logic, () => {
                frames.forEach((frame) => logic.actions.ingestAcpFrame(frame, 'live'))
            }).toFinishAllListeners()

            const assistants = logic.values.threadItems.filter((item) => item.type === 'assistant_message')
            expect(assistants.map((item) => item.text)).toEqual(['one', 'two'])
            const ids = assistants.map((item) => item.id)
            expect(new Set(ids).size).toEqual(ids.length)
        })
    })

    describe('resume-context filter (§6)', () => {
        it('drops the synthetic resume-context prompt on a resume run but keeps the genuine turn (§6)', async () => {
            const resumePrompt =
                'You are resuming a previous conversation. Here is the conversation history. Continue from where you left off.'
            const frames: StoredLogEntry[] = [
                notification('_posthog/run_started', { runId: 'run-1', sessionId: 'acp-1' }),
                sessionUpdate({ sessionUpdate: 'user_message_chunk', content: { type: 'text', text: resumePrompt } }),
                sessionUpdate({
                    sessionUpdate: 'user_message_chunk',
                    content: { type: 'text', text: 'break it down by country' },
                }),
            ]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                status: 'completed',
                state: { resume_from_run_id: 'run-0' },
            } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems.filter((item) => item.type === 'human_message').map((item) => item.text)
            ).toEqual(['break it down by country'])
        })

        it('keeps a "You are resuming…" message when the run is NOT a resume run (gate is resume-only)', async () => {
            const looksLikeResume = 'You are resuming a previous conversation. (but the user actually typed this)'
            const frames: StoredLogEntry[] = [
                notification('_posthog/run_started', { runId: 'run-1' }),
                sessionUpdate({
                    sessionUpdate: 'user_message_chunk',
                    content: { type: 'text', text: looksLikeResume },
                }),
            ]
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(frames as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems.filter((item) => item.type === 'human_message').map((item) => item.text)
            ).toEqual([looksLikeResume])
        })
    })

    describe('error mapping', () => {
        it('maps HTTP statuses to error envelopes', () => {
            expect(mapHttpStatusToStreamError(401)).toEqual({
                errorTitle: 'Cloud authentication expired',
                retryable: true,
                status: 401,
            })
            expect(mapHttpStatusToStreamError(403)).toEqual({
                errorTitle: 'Cloud access denied',
                retryable: true,
                status: 403,
            })
            expect(mapHttpStatusToStreamError(404)).toEqual({
                errorTitle: 'Conversation backing run not found',
                retryable: false,
                status: 404,
            })
            expect(mapHttpStatusToStreamError(406)).toEqual({
                errorTitle: 'Cloud stream unavailable',
                retryable: true,
                status: 406,
            })
            expect(mapHttpStatusToStreamError(500)).toEqual({
                errorTitle: 'Cloud stream failed',
                retryable: true,
                status: 500,
            })
            expect(mapHttpStatusToStreamError(undefined)).toEqual({
                errorTitle: 'Cloud stream failed',
                retryable: true,
            })
        })

        it('caps the backoff schedule at 2s/4s/8s/16s/30s', () => {
            expect([1, 2, 3, 4, 5].map(reconnectDelayMs)).toEqual([2000, 4000, 8000, 16000, 30000])
            expect(reconnectDelayMs(6)).toEqual(SSE_RECONNECT_MAX_DELAY_MS)
        })

        it('surfaces a named event:error frame verbatim', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            await MockStream.latest().emitErrorFrame({
                errorTitle: 'Sandbox crashed',
                errorMessage: 'boom',
                retryable: false,
            })

            expect(logic.values.sseStatus).toEqual('error')
        })
    })

    describe('bootstrap log loading state', () => {
        it('keeps log bootstrap loading after SSE opens until history is ready', async () => {
            let resolveRun: (run: { status: string }) => void = () => {}
            jest.mocked(tasksRunsRetrieve).mockReturnValue(
                new Promise((resolve) => {
                    resolveRun = resolve
                }) as Promise<any>
            )
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })

            expect(logic.values.bootstrapLoading).toBe(true)
            expect(logic.values.logBootstrapLoading).toBe(true)

            logic.actions.sseOpened()

            expect(logic.values.bootstrapLoading).toBe(false)
            expect(logic.values.logBootstrapLoading).toBe(true)

            logic.actions.bootstrapLogReady()

            expect(logic.values.logBootstrapLoading).toBe(false)

            resolveRun({ status: 'completed' })
            await expectLogic(logic).toFinishAllListeners()
        })

        it.each([
            { name: 'an existing run', justCreatedRun: false, captured: 1 },
            { name: 'a just-created run', justCreatedRun: true, captured: 0 },
        ])('reports history load time once for $name', async ({ justCreatedRun, captured }) => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed', state: {} } as any)
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                sessionUpdate({ sessionUpdate: 'agent_message', content: { type: 'text', text: 'Done.' } }),
            ] as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', justCreatedRun })
            }).toFinishAllListeners()

            const loaded = captureSpy.mock.calls.filter(([event]) => event === 'sandbox_run_history_loaded')
            expect(loaded.map(([, properties]) => properties)).toEqual(
                Array(captured).fill(
                    expect.objectContaining({ run_id: 'run-1', entry_count: 1, run_status: 'completed' })
                )
            )
        })

        it('times a retried history load from the retry, not the failed attempt', async () => {
            jest.useFakeTimers()
            try {
                const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed', state: {} } as any)
                const logs = jest.spyOn(api.tasks.runs, 'getLogEntries').mockRejectedValue({ status: 503 })

                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                await jest.advanceTimersByTimeAsync(30_000)
                expect(logic.values.bootstrapError?.retryable).toBe(true)
                await jest.advanceTimersByTimeAsync(60_000)
                logs.mockResolvedValue([])
                logic.actions.retryConnection()
                await jest.advanceTimersByTimeAsync(1_000)

                const loaded = captureSpy.mock.calls.filter(([event]) => event === 'sandbox_run_history_loaded')
                expect(loaded.map(([, properties]) => properties?.duration_ms < 5_000)).toEqual([true])
            } finally {
                jest.useRealTimers()
            }
        })

        it('keeps a newer bootstrap prefetch when a replaced bootstrap fails', async () => {
            const stale = deferred<Record<string, any>[]>()
            const signals: (AbortSignal | undefined)[] = []
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockImplementation((_task, _run, options) => {
                signals.push(options?.signal)
                return signals.length === 1 ? stale.promise : new Promise(() => {})
            })

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            logic.actions.bootstrapRun({ taskId: 'task-2', runId: 'run-2' })
            await flushPromises()
            stale.reject({ status: 404 })
            await flushPromises()

            expect(signals[1]?.aborted).toBe(false)
        })

        it('clears the bootstrap spinner for a terminal run whose history renders no rows', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'failed', state: {} } as any)
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(logic.values.hasThreadItems).toBe(false)
            expect(logic.values.bootstrapLoading).toBe(false)
            expect(api.tasks.runs.getLogPage).toHaveBeenCalledWith(
                'task-1',
                'run-1',
                expect.objectContaining({ view: 'thread' })
            )
        })

        it('stores bootstrap errors for inline task-run error UI', async () => {
            const error = mapHttpStatusToStreamError(404)

            await expectLogic(logic, () => {
                logic.actions.handleStreamError(error)
            }).toFinishAllListeners()

            expect(logic.values.logBootstrapLoading).toBe(false)
            expect(logic.values.bootstrapError).toEqual(error)
        })
    })

    describe('isThinking', () => {
        it('is on only while a started turn is incomplete, surviving non-terminal status updates', () => {
            expect(logic.values.isThinking).toEqual(false)

            logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
            expect(logic.values.isThinking).toEqual(true)

            logic.actions.handleTerminalStatus({ status: 'queued' })
            expect(logic.values.isThinking).toEqual(true)

            logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
            expect(logic.values.isThinking).toEqual(false)
        })

        it.each([
            ['a terminal run status', (): void => logic.actions.handleTerminalStatus({ status: 'failed' })],
            ['a stream error', (): void => logic.actions.handleStreamError({ errorTitle: 'x', retryable: true })],
        ])('turns off on %s even when turn_complete never arrives', (_case, act) => {
            logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
            expect(logic.values.isThinking).toEqual(true)

            act()
            expect(logic.values.isThinking).toEqual(false)
        })

        // A follow-up on the same run starts a new turn with no second run_started frame. It reaches
        // the thread as this composer's optimistic echo, as a wire user turn in one of its two forms,
        // or — for a follow-up sent from Slack, where the live stream carries no user turn at all —
        // only as the agent's first output.
        it.each([
            ['this composer', (): void => logic.actions.pushHumanMessage('and the mobile funnel?')],
            [
                'a wire _posthog/user_message',
                (): void =>
                    logic.actions.ingestAcpFrame(
                        notification('_posthog/user_message', { content: 'and the mobile funnel?' })
                    ),
            ],
            [
                'a wire session/update user_message',
                (): void =>
                    logic.actions.ingestAcpFrame(
                        sessionUpdate({ sessionUpdate: 'user_message', content: { text: 'and the mobile funnel?' } })
                    ),
            ],
            [
                'the agent producing output',
                (): void =>
                    logic.actions.ingestAcpFrame(
                        sessionUpdate({
                            sessionUpdate: 'agent_message_chunk',
                            messageId: 'm2',
                            content: { text: 'On' },
                        })
                    ),
            ],
        ])('re-raises on a follow-up turn opened by %s, with no new run_started', (_case, sendFollowUp) => {
            logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
            logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
            expect(logic.values.isThinking).toEqual(false)

            sendFollowUp()
            expect(logic.values.isThinking).toEqual(true)
        })

        it('re-raises for a queued follow-up whose user turn precedes the prior turn_complete', () => {
            logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
            // A follow-up sent while the first turn is still running is persisted when it is received,
            // so the replayed log carries it before that turn's completion.
            logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'and mobile?' }))
            logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
            expect(logic.values.isThinking).toEqual(false)

            logic.actions.ingestAcpFrame(
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', messageId: 'm2', content: { text: 'On' } })
            )
            expect(logic.values.isThinking).toEqual(true)
        })

        it.each([
            ['a mode change', { sessionUpdate: 'current_mode_update', currentModeId: 'auto' }],
            [
                'an empty message chunk',
                { sessionUpdate: 'agent_message_chunk', messageId: 'm1', content: { type: 'text', text: '' } },
            ],
            [
                'an empty thought chunk',
                { sessionUpdate: 'agent_thought_chunk', messageId: 't1', content: { type: 'text', text: '' } },
            ],
        ])('stays off after turn_complete on %s, which does not mean the agent is generating', (_case, update) => {
            logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
            logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))

            logic.actions.ingestAcpFrame(sessionUpdate(update))
            expect(logic.values.isThinking).toEqual(false)
        })

        it('is on during the cold-boot queued window before the first run_started', async () => {
            await expectLogic(logic, () => {
                logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            // currentRunStatus is 'queued' and runStarted is still false — the indicator must show.
            expect(logic.values.currentRunStatus).toEqual('queued')
            expect(logic.values.isThinking).toEqual(true)
        })
    })

    describe('streamPhase provisioning during open', () => {
        it.each(['completed', 'cancelled', 'failed'] as const)(
            'keeps the thread optimistic when continuing a %s run',
            async (status) => {
                const nextRun: TaskRunDetailDTOApi = {
                    id: 'run-2',
                    task: 'task-1',
                    stage: null,
                    branch: null,
                    status: TaskRunStatus.QUEUED,
                    environment: TaskRunEnvironment.CLOUD,
                    error_message: null,
                    output: null,
                    task_summary: null,
                    task_tags: [],
                    artifacts: [],
                    state: { resume_from_run_id: 'run-1' },
                }
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', justCreatedRun: true })
                await flushPromises()
                const originalStream = MockStream.latest()
                await originalStream.emitOpen()
                await originalStream.emitMessage(notification('_posthog/run_started', { runId: 'run-1' }), '100-0')
                await originalStream.emitMessage(notification('_posthog/user_message', { content: 'hello' }), '101-0')
                await originalStream.emitMessage(
                    sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Hi there' } }),
                    '102-0'
                )
                if (status === 'completed') {
                    await originalStream.emitMessage(notification('_posthog/turn_complete', {}), '103-0')
                }
                await originalStream.emitMessage({ type: 'task_run_state', status })
                const previousItems = logic.values.threadItems

                logic.actions.startOptimisticResume('continue')
                expect(logic.values.threadItems.slice(0, previousItems.length)).toEqual(previousItems)
                expect(logic.values.threadItems.at(-1)).toMatchObject({ type: 'human_message', text: 'continue' })
                expect(logic.values.streamPhase).toBe('provisioning')

                logic.actions.attachOptimisticResume('task-1', nextRun)
                await flushPromises()
                const resumedStream = MockStream.latest()
                await resumedStream.emitOpen()
                expect(resumedStream.options.lastEventId).toBeUndefined()
                expect(resumedStream.options.startLatest).toBe(false)
                expect(logic.values.bootstrappedRunId).toBe('run-2')
                expect(logic.values.streamPhase).toBe('provisioning')
                expect(logic.values.threadItems.slice(0, previousItems.length)).toEqual(previousItems)

                await resumedStream.emitMessage(notification('_posthog/run_started', { runId: 'run-2' }))
                await resumedStream.emitMessage(notification('_posthog/user_message', { content: 'continue' }))
                expect(logic.values.streamPhase).toBe('thinking')
                expect(logic.values.threadItems.filter((item) => item.text === 'continue')).toHaveLength(1)
                await resumedStream.emitMessage(
                    sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Continuing now' } })
                )
                await resumedStream.emitMessage(notification('_posthog/turn_complete', {}))
                await resumedStream.emitMessage({ type: 'task_run_state', status: 'completed' })

                logic.actions.startOptimisticResume('continue')
                expect(logic.values.streamPhase).toBe('provisioning')
                logic.actions.attachOptimisticResume('task-1', {
                    ...nextRun,
                    id: 'run-3',
                    state: { resume_from_run_id: 'run-2' },
                })
                await MockStream.latest().emitOpen()
                await MockStream.latest().emitMessage(notification('_posthog/user_message', { content: 'continue' }))
                expect(logic.values.threadItems.filter((item) => item.text === 'continue')).toHaveLength(2)
            }
        )

        it('rolls back only the pending message when a resume fails', () => {
            logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'hello' }), 'replay')
            logic.actions.markTurnComplete()
            logic.actions.handleTerminalStatus({ status: 'completed', replayedFromHistory: true })
            const previousItems = logic.values.threadItems
            logic.actions.startOptimisticResume('continue')
            logic.actions.ingestAcpFrame(
                notification('_posthog/console', { message: 'History finished loading', level: 'info' }),
                'replay'
            )
            const entryCount = logic.values.log.entries.length
            logic.actions.rollbackOptimisticResume()

            expect(logic.values.log.entries).toHaveLength(entryCount - 1)
            expect(logic.values.threadItems.filter((item) => item.type === 'human_message')).toEqual(previousItems)
            expect(logic.values.streamPhase).toBe('idle')
            expect(logic.values.turnComplete).toBe(true)
            expect(logic.values.awaitingOptimisticAttach).toBe(false)
        })

        it.each([false, true])(
            'reconciles incomplete history with a persisted successor message: %s',
            async (persisted) => {
                const run = {
                    id: 'run-2',
                    task: 'task-1',
                    stage: null,
                    branch: null,
                    status: TaskRunStatus.QUEUED,
                    environment: TaskRunEnvironment.CLOUD,
                    error_message: null,
                    output: null,
                    task_summary: null,
                    task_tags: [],
                    artifacts: [],
                    state: { resume_from_run_id: 'run-1' },
                    runtime_adapter: null,
                    model: null,
                    reasoning_effort: null,
                    log_url: null,
                    created_at: '2026-01-01T00:00:00Z',
                    updated_at: '2026-01-01T00:00:00Z',
                    completed_at: null,
                } satisfies TaskRunDetailDTOApi
                const history = [
                    notification('_posthog/run_started', { runId: 'run-1' }),
                    notification('_posthog/user_message', { content: 'continue' }),
                    sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Earlier answer' } }),
                    ...(persisted
                        ? [
                              notification('_posthog/run_started', { runId: 'run-2' }),
                              notification('_posthog/user_message', { content: 'continue' }),
                          ]
                        : []),
                ]
                jest.mocked(tasksRunsRetrieve).mockResolvedValue(run)
                jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(history)
                logic.actions.handleTerminalStatus({ status: 'completed', replayedFromHistory: true })
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                logic.actions.startOptimisticResume('continue')
                await expectLogic(logic, () =>
                    logic.actions.attachOptimisticResume('task-1', run)
                ).toFinishAllListeners()

                expect(logic.values.threadItems.filter((item) => item.text === 'continue')).toHaveLength(2)
                expect(logic.values.threadItems.some((item) => item.text === 'Earlier answer')).toBe(true)
                expect(logic.values.streamPhase).toBe(persisted ? 'thinking' : 'provisioning')
                // The reconciliation must not wipe the successor's seeded status — a null one hides the
                // composer, and a live run publishes no further state frame until it terminates.
                expect(logic.values.currentRunStatus).toBe('queued')
                expect(logic.values.turnComplete).toBe(false)
                expect(MockStream.latest().options.startLatest).toBe(false)
                await MockStream.latest().emitOpen()
                await MockStream.latest().emitMessage(notification('_posthog/user_message', { content: 'continue' }))
                expect(logic.values.threadItems.filter((item) => item.text === 'continue')).toHaveLength(2)
            }
        )

        it('stops provisioning when the incomplete-history successor is already terminal', async () => {
            const run = {
                id: 'run-2',
                task: 'task-1',
                stage: null,
                branch: null,
                status: TaskRunStatus.FAILED,
                environment: TaskRunEnvironment.CLOUD,
                error_message: 'Failed to start task workflow',
                output: null,
                task_summary: null,
                task_tags: [],
                artifacts: [],
                state: { resume_from_run_id: 'run-1' },
                runtime_adapter: null,
                model: null,
                reasoning_effort: null,
                log_url: null,
                created_at: '2026-01-01T00:00:00Z',
                updated_at: '2026-01-01T00:00:00Z',
                completed_at: '2026-01-01T00:00:01Z',
            } satisfies TaskRunDetailDTOApi
            jest.mocked(tasksRunsRetrieve).mockResolvedValue(run)
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                notification('_posthog/run_started', { runId: 'run-1' }),
                notification('_posthog/user_message', { content: 'continue' }),
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Earlier answer' } }),
            ])
            logic.actions.handleTerminalStatus({ status: 'completed', replayedFromHistory: true })
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            logic.actions.startOptimisticResume('continue')
            await expectLogic(logic, () => logic.actions.attachOptimisticResume('task-1', run)).toFinishAllListeners()

            expect(logic.values.runOpening).toEqual(false)
            expect(logic.values.streamPhase).toEqual('idle')
        })

        it('is provisioning while the open POST is in flight, before any SSE state exists', () => {
            expect(logic.values.streamPhase).toEqual('idle')

            // The conversations/open POST has started — no SSE/run status yet.
            logic.actions.setRunOpening(true)
            expect(logic.values.sseStatus).toEqual('idle')
            expect(logic.values.currentRunStatus).toEqual(null)
            expect(logic.values.streamPhase).toEqual('provisioning')
        })

        it.each([
            ['a stream error', (): void => logic.actions.handleStreamError({ errorTitle: 'x', retryable: true })],
            ['an injected error item', (): void => logic.actions.pushErrorItem('boom')],
        ])('clears the optimistic flag on %s', (_case, act) => {
            logic.actions.setRunOpening(true)
            expect(logic.values.runOpening).toEqual(true)

            act()
            expect(logic.values.runOpening).toEqual(false)
        })

        it('clears the optimistic flag once the SSE opens (openSseForRun)', async () => {
            logic.actions.setRunOpening(true)
            expect(logic.values.runOpening).toEqual(true)

            // openSseForRun runs an async listener that opens a stream — await it so no work leaks.
            await expectLogic(logic, () => {
                logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()
            expect(logic.values.runOpening).toEqual(false)
        })

        it('lets run_started win over the optimistic flag (thinking, not provisioning)', () => {
            logic.actions.setRunOpening(true)
            expect(logic.values.streamPhase).toEqual('provisioning')

            logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
            expect(logic.values.streamPhase).toEqual('thinking')
        })
    })

    describe('terminal-status handling', () => {
        it('closes the SSE and stops reconnects on a terminal task_run_state', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()
            await source.emitOpen()

            await expectLogic(logic, () => {
                logic.actions.handleTerminalStatus({ status: 'completed' })
            }).toFinishAllListeners()

            expect(logic.values.currentRunStatus).toEqual('completed')
            expect(source.closed).toEqual(true)
        })

        it('keeps the stream open on a non-terminal task_run_state', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()
            await source.emitOpen()

            await expectLogic(logic, () => {
                logic.actions.handleTerminalStatus({ status: 'in_progress' })
            }).toFinishAllListeners()

            expect(logic.values.currentRunStatus).toEqual('in_progress')
            expect(source.closed).toEqual(false)
        })
    })

    describe('runArtifacts (git context)', () => {
        const PR_URL = 'https://github.com/PostHog/posthog/pull/123'

        it('mergeRunArtifacts is latest-wins and ignores undefined/empty values', () => {
            const base = mergeRunArtifacts({}, { branch: 'feat/a', baseBranch: 'master' })
            expect(base).toEqual({ branch: 'feat/a', baseBranch: 'master' })

            // A later non-empty value overwrites; undefined/empty fields leave the prior value intact.
            const next = mergeRunArtifacts(base, { branch: 'feat/b', baseBranch: undefined, prUrl: '' })
            expect(next).toEqual({ branch: 'feat/b', baseBranch: 'master' })
        })

        it('extractRunArtifacts reads branch/base/pr from a bootstrap run and a live frame', () => {
            expect(
                extractRunArtifacts({
                    branch: 'feat/x',
                    state: { pr_base_branch: 'master', repository: 'PostHog/posthog' },
                    output: { pr_url: PR_URL },
                })
            ).toEqual({ branch: 'feat/x', baseBranch: 'master', repo: 'PostHog/posthog', prUrl: PR_URL })

            // A live task_run_state frame has no `state`, so only branch + pr_url are extracted.
            expect(extractRunArtifacts({ branch: 'feat/x', output: { pr_url: PR_URL } })).toEqual({
                branch: 'feat/x',
                prUrl: PR_URL,
            })
        })

        it('captures branch / base / pr from the bootstrap run fetch', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([] as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                status: 'completed',
                branch: 'feat/posthog-ai-sandboxes',
                state: { pr_base_branch: 'master' },
                output: { pr_url: PR_URL },
            } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(logic.values.runArtifacts).toEqual({
                branch: 'feat/posthog-ai-sandboxes',
                baseBranch: 'master',
                prUrl: PR_URL,
            })
            expect(logic.values.hasGitArtifacts).toBe(true)
        })

        it('captures the pr url from a live task_run_state frame', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            await MockStream.latest().emitOpen()

            await expectLogic(logic, async () => {
                await MockStream.latest().emitMessage({
                    type: 'task_run_state',
                    status: 'in_progress',
                    branch: 'feat/x',
                    output: { pr_url: PR_URL },
                })
            }).toFinishAllListeners()

            expect(logic.values.runArtifacts).toMatchObject({ branch: 'feat/x', prUrl: PR_URL })
            expect(logic.values.hasGitArtifacts).toBe(true)
        })

        it('stays empty and self-hideable for a run with no git context', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([] as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(logic.values.runArtifacts).toEqual({})
            expect(logic.values.hasGitArtifacts).toBe(false)
        })

        it('clears runArtifacts on reset', async () => {
            await expectLogic(logic, () => {
                logic.actions.mergeRunArtifacts({ branch: 'feat/x', prUrl: PR_URL })
            }).toFinishAllListeners()
            expect(logic.values.hasGitArtifacts).toBe(true)

            await expectLogic(logic, () => {
                logic.actions.reset()
            }).toFinishAllListeners()
            expect(logic.values.runArtifacts).toEqual({})
            expect(logic.values.hasGitArtifacts).toBe(false)
        })
    })

    describe('history reconciliation', () => {
        const chunk = (text: string, event_id?: string, first_event_id?: string): StoredLogEntry => ({
            ...sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text } }),
            event_id,
            first_event_id,
        })
        it.each([
            {
                name: 'saved coalesced range',
                history: [chunk('abc', 'boot-3', 'boot-1')],
                retained: [chunk('a', 'boot-1')],
                buffered: [chunk('b', 'boot-2'), chunk('c', 'boot-3'), chunk('d', 'boot-4')],
                expected: 'abcd',
            },
            {
                name: 'lagging snapshot',
                history: [chunk('a', 'boot-1')],
                retained: [chunk('abc', 'boot-3', 'boot-1')],
                buffered: [chunk('c', 'boot-3'), chunk('d', 'boot-4')],
                expected: 'abcd',
            },
            {
                name: 'identical messages with distinct IDs',
                history: [chunk('same', 'boot-1')],
                retained: [chunk('same', 'boot-1'), chunk('same', 'boot-2')],
                buffered: [chunk('same', 'boot-2'), chunk('same', 'boot-3')],
                expected: 'samesamesame',
            },
            {
                name: 'legacy history with identified live frames',
                history: [chunk('same')],
                retained: [],
                buffered: [chunk('same', 'boot-1'), chunk('same', 'boot-2')],
                expected: 'samesame',
            },
            {
                name: 'identified history with legacy live frames',
                history: [chunk('same', 'boot-1')],
                retained: [],
                buffered: [chunk('same'), chunk('same')],
                expected: 'samesame',
            },
            {
                name: 'legacy multiset overlap',
                history: [chunk('same')],
                retained: [chunk('same'), chunk('same')],
                buffered: [chunk('same'), chunk('same'), chunk('same')],
                expected: 'samesamesame',
            },
        ])('preserves output across $name', ({ history, retained, buffered, expected }) => {
            const log = reconcileRunLog(
                history,
                retained.map((entry) => ({ entry, source: 'live' })),
                buffered
            )
            expect(
                foldLogToThread(log.entries, { isResumeRun: false }).threadItems.find(
                    (item) => item.type === 'assistant_message'
                )?.text
            ).toBe(expected)
        })

        it.each([true, false])('retains the newest tool fields when saved state is newer: %s', (savedNewer) => {
            const tool = sessionUpdate({
                sessionUpdate: 'tool_call',
                toolCallId: 'tool-1',
                toolName: 'read',
                status: 'in_progress',
            })
            const old = {
                ...sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 'tool-1',
                    rawInput: { path: 'example.txt' },
                    rawOutput: 'partial',
                    status: 'in_progress',
                }),
                event_id: 'boot-2',
            }
            const latest = {
                ...sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 'tool-1',
                    rawOutput: 'complete',
                    status: 'completed',
                }),
                event_id: 'boot-3',
            }
            const log = reconcileRunLog(
                [tool, savedNewer ? latest : old],
                [tool, savedNewer ? old : latest].map((entry) => ({ entry, source: 'live' })),
                []
            )
            const invocation = foldLogToThread(log.entries, { isResumeRun: false }).toolInvocations.get('tool-1')
            expect(invocation).toMatchObject({
                status: 'completed',
                output: 'complete',
                input: { path: 'example.txt' },
            })
            expect(log.entries).toHaveLength(2)
        })

        it('keeps a newer buffered legacy tool update over a saved partial result', () => {
            const tool = sessionUpdate({
                sessionUpdate: 'tool_call',
                toolCallId: 'tool-1',
                toolName: 'read',
                status: 'in_progress',
            })
            const old = sessionUpdate({
                sessionUpdate: 'tool_call_update',
                toolCallId: 'tool-1',
                rawOutput: 'partial',
                status: 'in_progress',
            })
            const latest = sessionUpdate({
                sessionUpdate: 'tool_call_update',
                toolCallId: 'tool-1',
                rawOutput: 'complete',
                status: 'completed',
            })
            const log = reconcileRunLog([tool, old], [], [latest])
            expect(foldLogToThread(log.entries, { isResumeRun: false }).toolInvocations.get('tool-1')).toMatchObject({
                status: 'completed',
                output: 'complete',
            })
        })

        it.each(['posthog', 'chunk', 'message', 'both'])(
            'preserves optimistic messages while replacing their saved %s echoes',
            (format) => {
                const persisted = notification('_posthog/user_message', { content: 'First message' })
                const wire = sessionUpdate({
                    sessionUpdate: format === 'message' ? 'user_message' : 'user_message_chunk',
                    content: { type: 'text', text: 'First message' },
                })
                const saved = [
                    ...(format === 'posthog' ? [persisted] : format === 'both' ? [persisted, wire] : [wire]),
                    notification('_posthog/turn_complete', {}),
                ]
                const optimistic = ['First message', 'First message', 'Still sending'].map((content) => ({
                    entry: notification('_client/human_message', { content }),
                    source: 'client' as const,
                }))
                const log = reconcileRunLog(saved, optimistic, [])
                expect(
                    foldLogToThread(log.entries, { isResumeRun: false })
                        .threadItems.filter((item) => item.type === 'human_message')
                        .map((item) => item.text)
                ).toEqual(['First message', 'First message', 'Still sending'])
            }
        )

        it('keeps an unconfirmed resume echo that repeats more than one saved message', () => {
            const saved = ['Retry', 'Retry'].flatMap((content) => [
                notification('_posthog/user_message', { content }),
                notification('_posthog/turn_complete', {}),
            ])
            const unconfirmed = {
                entry: notification('_client/human_message', { content: 'Retry' }),
                source: 'client' as const,
            }

            const log = reconcileRunLog(saved, [unconfirmed], [], unconfirmed)

            expect(
                foldLogToThread(log.entries, { isResumeRun: false })
                    .threadItems.filter((item) => item.type === 'human_message')
                    .map((item) => item.text)
            ).toEqual(['Retry', 'Retry', 'Retry'])
        })

        it('renders a follow-up sent to the previous run once after the successor bootstraps', async () => {
            const run = {
                id: 'run-2',
                task: 'task-1',
                stage: null,
                branch: null,
                status: TaskRunStatus.QUEUED,
                environment: TaskRunEnvironment.CLOUD,
                error_message: null,
                output: null,
                task_summary: null,
                task_tags: [],
                artifacts: [],
                state: { resume_from_run_id: 'run-1' },
            } satisfies TaskRunDetailDTOApi
            const firstTurn = [
                notification('_posthog/run_started', { runId: 'run-1' }),
                notification('_posthog/user_message', { content: 'First question' }),
                notification('_posthog/turn_complete', {}),
            ]
            jest.mocked(tasksRunsRetrieve).mockResolvedValue(run)
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(firstTurn)
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            // A follow-up typed into the still-running run-1: an optimistic echo, then the server's.
            const wireEcho = sessionUpdate({
                sessionUpdate: 'user_message_chunk',
                content: { type: 'text', text: 'Follow-up' },
            })
            logic.actions.pushHumanMessage('Follow-up')
            await MockStream.latest().emitMessage(wireEcho)
            await MockStream.latest().emitMessage(notification('_posthog/turn_complete', {}))
            logic.actions.handleTerminalStatus({ status: 'completed' })

            // run-1 has since persisted the follow-up, and the next send opens run-2 over that chain.
            jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue([
                ...firstTurn,
                notification('_posthog/user_message', { content: 'Follow-up' }),
                wireEcho,
                notification('_posthog/turn_complete', {}),
                notification('_posthog/run_started', { runId: 'run-2' }),
                notification('_posthog/user_message', { content: 'Next question' }),
            ])
            logic.actions.startOptimisticResume('Next question')
            await expectLogic(logic, () => logic.actions.attachOptimisticResume('task-1', run)).toFinishAllListeners()

            expect(
                logic.values.threadItems.filter((item) => item.type === 'human_message').map((item) => item.text)
            ).toEqual(['First question', 'Follow-up', 'Next question'])
        })

        it.each(['history', 'retained', 'buffered'])(
            'preserves neutral notifications inside a coalesced range from %s',
            (source) => {
                const notice = {
                    ...notification('_posthog/task_notification', { taskId: 'background-1', summary: 'Work finished' }),
                    event_id: 'boot-2',
                    source_run_id: 'run-1',
                }
                const merged = { ...chunk('abc', 'boot-3', 'boot-1'), source_run_id: 'run-1' }
                const log = reconcileRunLog(
                    source === 'history' ? [merged] : [],
                    (source === 'retained' ? [notice, merged] : [notice]).map((entry) => ({ entry, source: 'live' })),
                    source === 'buffered' ? [merged] : []
                )
                expect(log.entries.map(({ entry }) => entry)).toEqual(expect.arrayContaining([notice, merged]))
                expect(log.entries).toHaveLength(2)
            }
        )

        it.each([false, true])(
            'recovers a completed optimistic turn and preserves a new follow-up: %s',
            async (followUp) => {
                jest.useFakeTimers()
                try {
                    logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', justCreatedRun: true })
                    await flushPromises()
                    const started = { ...notification('_posthog/run_started', {}), event_id: 'boot-1' }
                    const echo = {
                        ...sessionUpdate({
                            sessionUpdate: 'user_message_chunk',
                            content: { type: 'text', text: 'Repeat request' },
                        }),
                        event_id: 'boot-2',
                    }
                    const completed = { ...notification('_posthog/turn_complete', {}), event_id: 'boot-3' }
                    await MockStream.latest().emitMessage(started, '100-0')
                    logic.actions.pushHumanMessage('Repeat request')
                    await MockStream.latest().emitMessage(echo, '101-0')
                    await MockStream.latest().emitMessage(completed, '102-0')
                    if (followUp) {
                        logic.actions.pushHumanMessage('Repeat request')
                    }
                    jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue([started, echo, completed])
                    await MockStream.latest().emitClose()
                    await jest.advanceTimersByTimeAsync(SSE_RECONNECT_BASE_DELAY_MS)
                    expect(
                        logic.values.threadItems
                            .filter((item) => item.type === 'human_message')
                            .map((item) => item.text)
                    ).toEqual(followUp ? ['Repeat request', 'Repeat request'] : ['Repeat request'])
                    expect(logic.values.turnComplete).toBe(!followUp)
                    expect(logic.values.isThinking).toBe(followUp)
                } finally {
                    jest.useRealTimers()
                }
            }
        )

        it('retains resumed backlog ownership when reconnecting after the run marker', async () => {
            jest.useFakeTimers()
            try {
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                    id: 'run-2',
                    task: 'task-1',
                    stage: null,
                    branch: null,
                    status: 'in_progress',
                    environment: TaskRunEnvironment.CLOUD,
                    error_message: null,
                    output: null,
                    task_summary: null,
                    task_tags: [],
                    artifacts: [],
                    state: { resume_from_run_id: 'run-1' },
                })
                const firstRun = notification('_posthog/run_started', { runId: 'run-1' })
                const secondRun = notification('_posthog/run_started', { runId: 'run-2' })
                const firstChunk = chunk('a', 'boot-1')
                const secondChunk = chunk('b', 'boot-2')
                jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue([firstRun, secondRun, firstChunk])
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-2' })
                await flushPromises()
                await MockStream.latest().emitMessage(secondRun, 'log-1')
                await MockStream.latest().emitMessage(firstChunk, 'log-2')
                jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue([
                    firstRun,
                    secondRun,
                    firstChunk,
                    secondChunk,
                ])
                await MockStream.latest().emitClose()
                await jest.advanceTimersByTimeAsync(SSE_RECONNECT_BASE_DELAY_MS)
                expect(MockStream.latest().options.lastEventId).toBe('log-2')
                await MockStream.latest().emitMessage(secondChunk, 'log-3')
                expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toBe('ab')
            } finally {
                jest.useRealTimers()
            }
        })

        it('reconciles coalesced backlog frames that arrive after the history request', async () => {
            jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue([chunk('a', 'boot-1')])
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const notice = {
                ...notification('_posthog/task_notification', { taskId: 'background-1', summary: 'Work finished' }),
                event_id: 'boot-2',
            }
            await MockStream.latest().emitMessage(notice, 'log-0')
            await MockStream.latest().emitMessage(chunk('abc', 'boot-4', 'boot-1'), 'log-1')
            await MockStream.latest().emitMessage(chunk('a', 'boot-1'), '100-0')
            await MockStream.latest().emitMessage(chunk('b', 'boot-3'), '101-0')
            await MockStream.latest().emitMessage(chunk('c', 'boot-4'), '102-0')
            expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toBe('abc')
            expect(
                logic.values.log.entries.some(({ entry }) => entry.notification.method === '_posthog/task_notification')
            ).toBe(true)
        })

        it('reconciles and deduplicates coalesced thought chunks', () => {
            const thought = (text: string, id: string, first?: string): StoredLogEntry => ({
                ...sessionUpdate({ sessionUpdate: 'agent_thought_chunk', content: { text } }),
                event_id: id,
                first_event_id: first,
            })
            const saved = thought('abc', 'boot-3', 'boot-1')
            const chunks = [thought('a', 'boot-1'), thought('b', 'boot-2'), thought('c', 'boot-3')]
            const result = reconcileRunLog([saved], [], [...chunks, saved])
            expect(result.entries.map(({ entry }) => entry)).toEqual([saved])
            const merged = mergeCoalescedRunLog(
                { entries: chunks.map((entry) => ({ entry, source: 'live' as const })), toolUpdateIndex: {} },
                saved
            )
            expect(merged.entries.map(({ entry }) => entry)).toEqual([saved])
        })

        it('merges a coalesced frame into a long transcript without losing unrelated entries', () => {
            const entries = Array.from({ length: 2000 }, (_, index) => ({
                entry: chunk(`Message ${index}`, `boot-${index * 2 + 2}`, `boot-${index * 2 + 1}`),
                source: 'replay' as const,
            }))
            const incoming = chunk('Expanded first message', 'boot-2', 'boot-1')
            const log = mergeCoalescedRunLog({ entries, toolUpdateIndex: {} }, incoming)
            expect(log.entries).toEqual([{ entry: incoming, source: 'live' }, ...entries.slice(1)])
            const recovered = reconcileRunLog(
                entries.slice(0, 1000).map(({ entry }) => entry),
                entries,
                []
            )
            expect(recovered.entries.map(({ entry }) => entry)).toEqual(entries.map(({ entry }) => entry))
        })

        it('recognizes a legacy tool update whose history copy has the tool response reduced', async () => {
            const toolEvent = jest.fn()
            toolStreamEventsLogic.actions.registerToolListener('reduced-history', { tools: '*', onEvent: toolEvent })
            const call = sessionUpdate({
                sessionUpdate: 'tool_call',
                toolCallId: 'tool-1',
                title: 'Run',
                status: 'pending',
            })
            const update = (toolResponse?: Record<string, unknown>): StoredLogEntry =>
                sessionUpdate({
                    sessionUpdate: 'tool_call_update',
                    toolCallId: 'tool-1',
                    status: 'completed',
                    _meta: { claudeCode: { toolName: 'Bash', ...(toolResponse ? { toolResponse } : {}) } },
                })
            jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue([call, update()] as any)
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            await MockStream.latest().emitMessage(call, 'log-0')
            await MockStream.latest().emitMessage(update({ stdout: 'output', stderr: '' }), 'log-1')
            await flushPromises()

            expect(toolEvent.mock.calls.map(([event]) => event.phase)).toEqual([])
        })

        it.each([false, true])(
            'deduplicates late legacy backlog while preserving repeated live output: history first %s',
            async (historyFirst) => {
                const history = deferred<unknown[]>()
                jest.mocked(api.tasks.runs.getLogEntries).mockReturnValue(
                    history.promise as Promise<Record<string, unknown>[]>
                )
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                await flushPromises()
                const saved = chunk('Saved output.')
                if (!historyFirst) {
                    await MockStream.latest().emitMessage(saved, 'log-1')
                }
                history.resolve([null, [], { metadata: 'example' }, saved])
                await flushPromises()
                if (historyFirst) {
                    await MockStream.latest().emitMessage(saved, 'log-1')
                }
                expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toBe(
                    'Saved output.'
                )
                await MockStream.latest().emitMessage(saved, '200-0')
                await new Promise(requestAnimationFrame)
                expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toBe(
                    'Saved output.Saved output.'
                )
                await MockStream.latest().emitMessage(saved, 'log-2')
                await new Promise(requestAnimationFrame)
                expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toBe(
                    'Saved output.Saved output.Saved output.'
                )
            }
        )

        it('rebuilds history without repeating tool or turn reactions and resolved approvals', async () => {
            jest.useFakeTimers()
            const capture = jest.spyOn(posthog, 'capture')
            const toolEvent = jest.fn()
            const turnEvent = jest.fn()
            toolStreamEventsLogic.actions.registerToolListener('history-side-effects', {
                tools: '*',
                onEvent: toolEvent,
                onTurnComplete: turnEvent,
                includeReplay: true,
            })
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', justCreatedRun: true })
            await flushPromises()
            const frames = [
                {
                    ...sessionUpdate({
                        sessionUpdate: 'tool_call',
                        toolCallId: 'tool-1',
                        toolName: 'read',
                        status: 'in_progress',
                    }),
                    event_id: 'boot-1',
                },
                {
                    ...sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'tool-1', status: 'completed' }),
                    event_id: 'boot-2',
                },
                { ...notification('_posthog/turn_complete', {}), event_id: 'boot-3' },
            ]
            for (const [index, frame] of frames.entries()) {
                await MockStream.latest().emitMessage(frame, `${index + 1}-0`)
            }
            logic.actions.markPermissionRequestResolved('resolved-approval')
            const before = {
                tools: toolEvent.mock.calls.length,
                turns: turnEvent.mock.calls.length,
                completed: capture.mock.calls.filter(([event]) => event === 'tool_call_completed').length,
            }
            jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue(frames)
            await MockStream.latest().emitClose()
            await jest.advanceTimersByTimeAsync(2000)
            expect(toolEvent).toHaveBeenCalledTimes(before.tools)
            expect(turnEvent).toHaveBeenCalledTimes(before.turns)
            expect(capture.mock.calls.filter(([event]) => event === 'tool_call_completed')).toHaveLength(
                before.completed
            )
            expect(logic.values.resolvedPermissionRequestIds.has('resolved-approval')).toBe(true)
            expect(tasksRunsCommandCreate).not.toHaveBeenCalled()
            jest.useRealTimers()
        })
    })

    describe('network recovery ownership', () => {
        beforeEach(() => jest.useFakeTimers())
        afterEach(() => jest.useRealTimers())

        it.each([new TypeError('Network unavailable'), { status: 0 }, { status: 503 }])(
            'recovers a drop even when its status probe fails with %s, then restores saved output',
            async (error) => {
                const capture = jest.spyOn(posthog, 'capture')
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', justCreatedRun: true })
                await flushPromises()
                const first = {
                    ...sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'First. ' } }),
                    event_id: 'boot-1',
                }
                const saved = {
                    ...sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'Saved offline. ' } }),
                    event_id: 'boot-2',
                }
                await MockStream.latest().emitMessage(first, '100-0')
                jest.mocked(tasksRunsRetrieve).mockRejectedValueOnce(error)
                jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue([first, saved])
                await MockStream.latest().emitClose()
                expect(logic.values.sseStatus).toBe('reconnecting')
                expect(logic.values.currentRunStatus).toBe('queued')
                await jest.advanceTimersByTimeAsync(2000)
                expect(MockStream.latest().options.lastEventId).toBe('100-0')
                await MockStream.latest().emitMessage(saved, '101-0')
                expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toBe(
                    'First. Saved offline. '
                )
                expect(logic.values.historyComplete).toBe(true)
                expect(logic.values.sseStatus).toBe('open')
                expect(capture.mock.calls.filter(([event]) => event === 'sandbox_stream_recovered')).toHaveLength(1)
                expect(capture.mock.calls.filter(([event]) => event === 'sandbox_stream_disconnected')).toHaveLength(0)
            }
        )

        it.each(['metadata', 'history'] as const)(
            'pauses after %s exhaustion until one guarded Retry',
            async (phase) => {
                const request =
                    phase === 'metadata' ? jest.mocked(tasksRunsRetrieve) : jest.mocked(api.tasks.runs.getLogEntries)
                request.mockRejectedValue({ status: 503 })
                logic.actions.pushHumanMessage('Keep this message')
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                await flushPromises()
                await jest.advanceTimersByTimeAsync(2000)
                await jest.advanceTimersByTimeAsync(4000)
                expect(request).toHaveBeenCalledTimes(3)
                expect(logic.values.historyComplete).toBe(false)
                expect(logic.values.threadItems.some((item) => item.text === 'Keep this message')).toBe(true)
                expect(logic.values.runConnectionState).toMatchObject({ kind: 'connection_failed', retryable: true })
                window.dispatchEvent(new Event('online'))
                document.dispatchEvent(new Event('visibilitychange'))
                await jest.advanceTimersByTimeAsync(120000)
                expect(request).toHaveBeenCalledTimes(3)
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as TaskRunDetailDTOApi)
                jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue([])
                const attempts = jest.mocked(tasksRunsRetrieve).mock.calls.length
                logic.actions.retryConnection()
                logic.actions.retryConnection()
                expect(logic.values.runConnectionState?.kind).not.toBe('connection_failed')
                await flushPromises()
                expect(tasksRunsRetrieve).toHaveBeenCalledTimes(attempts + 1)
                expect(logic.values.sseStatus).toBe('open')
                expect(logic.values.historyComplete).toBe(true)
                expect(tasksRunsCommandCreate).not.toHaveBeenCalled()
            }
        )

        it.each([401, 403, 406, 404, 400])('does not automatically retry HTTP %s', async (status) => {
            jest.mocked(tasksRunsRetrieve).mockRejectedValue({ status })
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            await jest.advanceTimersByTimeAsync(120000)
            expect(tasksRunsRetrieve).toHaveBeenCalledTimes(1)
            expect(logic.values.runConnectionState).toMatchObject({
                kind: 'connection_failed',
                retryable: [401, 403, 406].includes(status),
            })
            expect(logic.values.currentRunStatus).not.toBe('failed')
        })

        it.each(
            ['close', 'reset', 'unmount', 'project', 'run', 'terminal'].flatMap((change) =>
                [false, true].map((reject) => ({ change, reject }))
            )
        )('ignores delayed metadata after $change (reject=$reject)', async ({ change, reject }) => {
            const metadata = deferred<TaskRunDetailDTOApi>()
            jest.mocked(tasksRunsRetrieve).mockReturnValueOnce(metadata.promise)
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            const signal = jest.mocked(tasksRunsRetrieve).mock.calls[0][3]?.signal
            if (change === 'close') {
                logic.actions.closeSse()
            }
            if (change === 'reset') {
                logic.actions.reset()
            }
            if (change === 'unmount') {
                logic.unmount()
                logic.mount()
            }
            if (change === 'project') {
                projectLogic.actions.loadCurrentProjectSuccess({ id: 998 } as any)
            }
            if (change === 'run') {
                logic.actions.bootstrapRun({ taskId: 'task-2', runId: 'run-2', justCreatedRun: true })
            }
            if (change === 'terminal') {
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as TaskRunDetailDTOApi)
                logic.actions.streamEnded()
            }
            await flushPromises()
            const opened = MockStream.connections.length
            if (reject) {
                metadata.reject({ status: 404 })
            } else {
                metadata.resolve({ status: 'failed', branch: 'stale-branch' } as TaskRunDetailDTOApi)
            }
            await flushPromises()
            expect(MockStream.connections).toHaveLength(opened)
            expect(logic.values.runArtifacts.branch).not.toBe('stale-branch')
            expect(logic.values.currentRunStatus).not.toBe('failed')
            expect(logic.values.bootstrapError).toBeNull()
            expect(signal?.aborted).toBe(true)
        })

        it.each(['close', 'unmount', 'project', 'run', 'terminal'])(
            'ignores delayed history failures after %s',
            async (change) => {
                const history = deferred<Record<string, any>[]>()
                jest.mocked(api.tasks.runs.getLogEntries).mockReturnValueOnce(history.promise)
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                await flushPromises()
                const signal = jest.mocked(api.tasks.runs.getLogEntries).mock.calls[0][2]?.signal
                if (change === 'close') {
                    logic.actions.closeSse()
                }
                if (change === 'unmount') {
                    logic.unmount()
                    logic.mount()
                }
                if (change === 'project') {
                    projectLogic.actions.loadCurrentProjectSuccess({ id: 998 } as any)
                }
                if (change === 'run') {
                    logic.actions.bootstrapRun({ taskId: 'task-2', runId: 'run-2', justCreatedRun: true })
                }
                if (change === 'terminal') {
                    jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as TaskRunDetailDTOApi)
                    logic.actions.streamEnded()
                }
                await flushPromises()
                const opened = MockStream.connections.length
                history.reject({ status: 404 })
                await flushPromises()
                expect(MockStream.connections).toHaveLength(opened)
                expect(logic.values.bootstrapError).toBeNull()
                expect(signal?.aborted).toBe(true)
            }
        )

        it('ignores a handshake that resolves after close without starting a reader', async () => {
            const response = deferred<Response>()
            jest.mocked(api.tasks.runs.openStream).mockReturnValueOnce(response.promise)
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', justCreatedRun: true })
            await flushPromises()
            logic.actions.closeSse()
            const getReader = jest.fn()
            response.resolve({ body: { getReader } } as unknown as Response)
            await flushPromises()
            expect(getReader).not.toHaveBeenCalled()
            expect(logic.values.sseStatus).toBe('closed')
        })

        it('rolls back a discarded buffer cursor and rejects its late history response', async () => {
            const history = deferred<Record<string, any>[]>()
            jest.mocked(api.tasks.runs.getLogEntries).mockReturnValueOnce(history.promise)
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const entry = {
                ...sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'Recovered' } }),
                event_id: 'boot-1',
            }
            await MockStream.latest().emitMessage(entry, '200-0')
            expect(window.sessionStorage.getItem('posthog-ai:stream-resume:run-1')).toBeNull()
            await MockStream.latest().emitClose()
            await jest.advanceTimersByTimeAsync(2000)
            expect(MockStream.latest().options.lastEventId).toBeUndefined()
            expect(MockStream.latest().options.startLatest).toBe(false)
            await MockStream.latest().emitMessage(entry, '200-0')
            history.resolve([
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'Stale history' } }),
            ])
            await flushPromises()
            expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toBe('Recovered')
            expect(window.sessionStorage.getItem('posthog-ai:stream-resume:run-1')).toBe('200-0')
        })

        it('keeps buffered output when the stream drops before history arrives', async () => {
            const firstHistory = deferred<Record<string, unknown>[]>()
            jest.mocked(api.tasks.runs.getLogEntries).mockReturnValueOnce(firstHistory.promise)
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            await MockStream.latest().emitMessage(
                {
                    ...sessionUpdate({
                        sessionUpdate: 'agent_message',
                        messageId: 'reply',
                        content: { text: 'Recovered' },
                    }),
                    event_id: 'reply-1',
                },
                '200-0'
            )
            await MockStream.latest().emitClose()
            await jest.advanceTimersByTimeAsync(2000)
            await flushPromises()

            expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toBe('Recovered')
            firstHistory.resolve([])
            await flushPromises()
            expect(logic.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toBe('Recovered')
        })

        it.each(['status', 'history'] as const)(
            'retries terminal %s without reopening an ended stream',
            async (failure) => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', justCreatedRun: true })
                await flushPromises()
                await MockStream.latest().emitMessage(notification('_posthog/run_started', {}))
                if (failure === 'status') {
                    jest.mocked(tasksRunsRetrieve).mockRejectedValue({ status: 503 })
                } else {
                    jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'failed' } as TaskRunDetailDTOApi)
                    jest.mocked(api.tasks.runs.getLogEntries).mockRejectedValue({ status: 503 })
                }
                await MockStream.latest().emitStreamEnd()
                expect(logic.values.isThinking).toBe(false)
                await jest.advanceTimersByTimeAsync(2000)
                await jest.advanceTimersByTimeAsync(4000)
                expect(logic.values.runConnectionState).toMatchObject({ kind: 'connection_failed', retryable: true })
                expect(logic.values.currentRunStatus).toBe(failure === 'status' ? 'queued' : 'failed')
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'failed' } as TaskRunDetailDTOApi)
                jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue([
                    sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Final saved output' } }),
                ])
                logic.actions.retryConnection()
                logic.actions.retryConnection()
                await flushPromises()
                expect(logic.values.runConnectionState).toBeNull()
                expect(logic.values.threadItems.some((item) => item.text === 'Final saved output')).toBe(true)
                expect(MockStream.connections).toHaveLength(1)
                logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
                expect(MockStream.connections).toHaveLength(1)
            }
        )

        it.each(['metadata', 'history'])(
            'retries a read-only %s failure without opening SSE or sending commands',
            async (failure) => {
                const viewer = runStreamLogic({ streamKey: 'read-only-retry', replayOnly: true })
                const unmount = viewer.mount()
                try {
                    jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                        id: 'run-1',
                        task: 'task-1',
                        stage: null,
                        branch: null,
                        status: 'in_progress',
                        environment: TaskRunEnvironment.CLOUD,
                        error_message: null,
                        output: null,
                        task_summary: null,
                        task_tags: [],
                        artifacts: [],
                        state: { resume_from_run_id: 'run-0' },
                    })
                    jest.mocked(api.tasks.runs.getLogEntries).mockResolvedValue([
                        sessionUpdate({
                            sessionUpdate: 'user_message_chunk',
                            content: { text: 'You are resuming a previous conversation. Example context' },
                        }),
                        sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Recovered output' } }),
                    ])
                    if (failure === 'metadata') {
                        jest.mocked(tasksRunsRetrieve).mockRejectedValueOnce({ status: 403 })
                    } else {
                        jest.mocked(api.tasks.runs.getLogEntries).mockRejectedValueOnce({ status: 403 })
                    }
                    viewer.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                    await flushPromises()
                    expect(viewer.values.runConnectionState?.retryable).toBe(true)
                    viewer.actions.retryConnection()
                    await flushPromises()
                    expect(viewer.values.currentRunStatus).toBe('in_progress')
                    expect(viewer.values.isBootstrapResumeRun).toBe(true)
                    expect(viewer.values.threadItems.map((item) => item.text)).toEqual(['Recovered output'])
                    expect(viewer.values.historyComplete).toBe(true)
                    expect(viewer.values.isThinking).toBe(false)
                    expect(MockStream.connections).toHaveLength(0)
                    expect(tasksRunsCommandCreate).not.toHaveBeenCalled()
                } finally {
                    unmount()
                }
            }
        )

        it('aborts retryable SSE error readers so EOF schedules only one recovery', async () => {
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', justCreatedRun: true })
            await flushPromises()
            const stream = MockStream.latest()
            await stream.emitErrorFrame({ retryable: true, errorTitle: 'Try again' })
            await stream.emitClose()
            expect(stream.closed).toBe(true)
            expect(logic.values.cumulativeReconnectAttempt).toBe(1)
            await jest.advanceTimersByTimeAsync(2000)
            expect(MockStream.connections).toHaveLength(2)
            expect(logic.values.sseStatus).toBe('open')
        })

        it.each(['metadata', 'handshake', 'history'] as const)('bounds stalled %s requests', async (phase) => {
            const stalled = new Promise<never>(() => {})
            if (phase === 'metadata') {
                jest.mocked(tasksRunsRetrieve).mockReturnValue(stalled)
            }
            if (phase === 'handshake') {
                jest.mocked(api.tasks.runs.openStream).mockReturnValue(stalled)
            }
            if (phase === 'history') {
                jest.mocked(api.tasks.runs.getLogEntries).mockReturnValue(stalled)
            }
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            await jest.advanceTimersByTimeAsync(phase === 'history' ? 60000 : 30000)
            expect(logic.values.sseStatus).toBe('reconnecting')
            expect(logic.values.currentRunStatus).not.toBe('failed')
            if (phase === 'metadata') {
                await jest.advanceTimersByTimeAsync(2000 + 30000 + 4000 + 30000)
            }
            expect(logic.values.runConnectionState?.kind).toBe(
                phase === 'metadata' ? 'connection_failed' : 'reconnecting'
            )
        })

        it('recovers a stalled stream and treats keepalives as activity', async () => {
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', justCreatedRun: true })
            await flushPromises()
            await jest.advanceTimersByTimeAsync(59000)
            await MockStream.latest().emitMessage({ type: 'keepalive' })
            await jest.advanceTimersByTimeAsync(59000)
            expect(MockStream.connections).toHaveLength(1)
            await jest.advanceTimersByTimeAsync(1000)
            expect(logic.values.sseStatus).toBe('reconnecting')
            await jest.advanceTimersByTimeAsync(2000)
            expect(MockStream.connections).toHaveLength(2)
        })
    })

    describe('reconnect / backoff', () => {
        it('refetches and surfaces terminal status on a drop, without reopening', async () => {
            const getSpy = jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            await MockStream.latest().emitOpen()

            const beforeDrop = MockStream.connections.length
            logic.actions.sseDropped()
            await flushPromises()

            expect(getSpy).toHaveBeenCalledWith('997', 'task-1', 'run-1', { signal: expect.any(AbortSignal) })
            expect(logic.values.currentRunStatus).toEqual('completed')
            // No new connection was opened (terminal → no reconnect).
            expect(MockStream.connections.length).toEqual(beforeDrop)
        })

        it('backs off and reopens on a drop while the run is non-terminal', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            await MockStream.latest().emitOpen()
            const beforeDrop = MockStream.connections.length

            jest.useFakeTimers()
            logic.actions.sseDropped()
            await flushPromises()

            expect(logic.values.sseStatus).toEqual('reconnecting')
            expect(logic.values.reconnectAttempt).toEqual(1)

            await jest.advanceTimersByTimeAsync(2000)
            expect(MockStream.connections.length).toEqual(beforeDrop + 1)
            // Without a committed cursor, replay from the beginning so the reconnect cannot skip output.
            expect(MockStream.latest().options.startLatest).toEqual(false)
            expect(MockStream.latest().options.lastEventId).toBeUndefined()
            jest.useRealTimers()
        })

        it('resumes from the last-seen event id via the Last-Event-ID header on reconnect', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            // A live frame stamps its Redis stream id as the resume cursor.
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '1700-0')

            jest.useFakeTimers()
            logic.actions.sseDropped()
            await flushPromises()
            await jest.advanceTimersByTimeAsync(2000)

            // The reconnect resumes exactly after the last-seen frame — header set, no start=latest.
            expect(MockStream.latest().options.lastEventId).toEqual('1700-0')
            jest.useRealTimers()
        })

        it('rebuilds from history and replays the stream window when the server reports the cursor trimmed', async () => {
            const logsSpy = jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            await MockStream.latest().emitOpen()
            expect(logsSpy).toHaveBeenCalledTimes(1)
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '1700-0')
            await MockStream.latest().emitEndFrame({ type: 'resync', reason: 'trimmed' })

            jest.useFakeTimers()
            await MockStream.latest().emitClose()
            await flushPromises()
            await jest.advanceTimersByTimeAsync(2000)

            // The reopen reads the whole surviving window (no cursor, no start=latest) so the seam dedupe
            // can fill in the in-progress turn, and history is re-read once the connection is up.
            expect(MockStream.latest().options.lastEventId).toBeUndefined()
            expect(MockStream.latest().options.startLatest).toEqual(false)
            expect(window.sessionStorage.getItem('posthog-ai:stream-resume:run-1')).toBeNull()
            jest.useRealTimers()
            await MockStream.latest().emitOpen()
            expect(logsSpy).toHaveBeenCalledTimes(2)

            // A drop before any replayed frame arrives must not fall back to start=latest.
            jest.useFakeTimers()
            await MockStream.latest().emitClose()
            await flushPromises()
            await jest.advanceTimersByTimeAsync(2000)
            expect(MockStream.latest().options.lastEventId).toBeUndefined()
            expect(MockStream.latest().options.startLatest).toEqual(false)
            jest.useRealTimers()
            await MockStream.latest().emitOpen()
            expect(logsSpy).toHaveBeenCalledTimes(3)
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '1800-0')

            // Once a replayed frame establishes a cursor, a drop resumes from it as usual.
            jest.useFakeTimers()
            await MockStream.latest().emitClose()
            await flushPromises()
            await jest.advanceTimersByTimeAsync(2000)
            expect(MockStream.latest().options.lastEventId).toEqual('1800-0')
            jest.useRealTimers()
        })

        it('re-reads history after a resync on a run whose stream was opened directly', async () => {
            const logsSpy = jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: false })
            await flushPromises()
            await MockStream.latest().emitOpen()
            expect(logsSpy).not.toHaveBeenCalled()
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '1700-0')
            await MockStream.latest().emitEndFrame({ type: 'resync', reason: 'trimmed' })

            jest.useFakeTimers()
            await MockStream.latest().emitClose()
            await flushPromises()
            await jest.advanceTimersByTimeAsync(2000)
            expect(MockStream.latest().options.lastEventId).toBeUndefined()
            expect(MockStream.latest().options.startLatest).toEqual(false)
            jest.useRealTimers()
            await MockStream.latest().emitOpen()
            expect(logsSpy).toHaveBeenCalledTimes(1)
        })

        it('replays the surviving window when a send reopens the run while a resync is pending', async () => {
            const logsSpy = jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: false })
            await flushPromises()
            await MockStream.latest().emitOpen()
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '1700-0')
            await MockStream.latest().emitEndFrame({ type: 'resync', reason: 'trimmed' })
            await MockStream.latest().emitClose()
            await flushPromises()

            // A follow-up send reopens the same run and would otherwise skip to the tail.
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: true })
            await flushPromises()

            expect(MockStream.latest().options.lastEventId).toBeUndefined()
            expect(MockStream.latest().options.startLatest).toEqual(false)
            await MockStream.latest().emitOpen()
            expect(logsSpy).toHaveBeenCalledTimes(1)
        })

        it('re-reads history when a directly opened run finishes during a resync', async () => {
            const logsSpy = jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: false })
            await flushPromises()
            await MockStream.latest().emitOpen()
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '1700-0')
            await MockStream.latest().emitEndFrame({ type: 'resync', reason: 'trimmed' })
            await MockStream.latest().emitClose()
            await flushPromises()

            expect(logsSpy).toHaveBeenCalledTimes(1)
            expect(logic.values.currentRunStatus).toEqual('completed')
        })

        it('releases the live turn when the resync recovers its completion from history', async () => {
            const turnComplete = notification('_posthog/turn_complete', { stopReason: 'end_turn' })
            let resolveLogs: (entries: StoredLogEntry[]) => void = async () => {}
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockReturnValue(
                new Promise<StoredLogEntry[]>((resolve) => (resolveLogs = resolve)) as any
            )
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: false })
            await flushPromises()
            await MockStream.latest().emitOpen()
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '1700-0')
            await MockStream.latest().emitEndFrame({ type: 'resync', reason: 'trimmed' })

            jest.useFakeTimers()
            await MockStream.latest().emitClose()
            await flushPromises()
            await jest.advanceTimersByTimeAsync(2000)
            jest.useRealTimers()
            await MockStream.latest().emitOpen()

            // The turn ended during the outage: the replayed window carries the completion the client
            // never saw live, and the history read that is still in flight carries it too.
            await MockStream.latest().emitMessage(turnComplete, '1800-0')
            expect(logic.values.turnComplete).toEqual(false)

            resolveLogs([notification('_posthog/run_started', {}), turnComplete])
            await flushPromises()

            expect(logic.values.turnComplete).toEqual(true)
            await expectLogic(logic).toDispatchActions([logic.actionCreators.markTurnComplete(false)])
        })

        it('keeps the turn open when the replayed completion belongs to an older turn', async () => {
            const turnComplete = notification('_posthog/turn_complete', { stopReason: 'end_turn' })
            let resolveLogs: (entries: StoredLogEntry[]) => void = async () => {}
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockReturnValue(
                new Promise<StoredLogEntry[]>((resolve) => (resolveLogs = resolve)) as any
            )
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: false })
            await flushPromises()
            await MockStream.latest().emitOpen()
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '1700-0')
            await MockStream.latest().emitEndFrame({ type: 'resync', reason: 'trimmed' })

            jest.useFakeTimers()
            await MockStream.latest().emitClose()
            await flushPromises()
            await jest.advanceTimersByTimeAsync(2000)
            jest.useRealTimers()
            await MockStream.latest().emitOpen()

            await MockStream.latest().emitMessage(
                sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 'call-1', status: 'in_progress' }),
                '1800-0'
            )

            resolveLogs([notification('_posthog/run_started', {}), turnComplete])
            await flushPromises()

            expect(logic.values.turnComplete).toEqual(true)
            await expectLogic(logic).toNotHaveDispatchedActions([logic.actionCreators.markTurnComplete(false)])
        })

        it('restores history even when the final run lookup fails on a terminal resync', async () => {
            const getLogEntriesSpy = jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])
            jest.mocked(tasksRunsRetrieve).mockRejectedValue({ status: 500 })

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: false })
            await flushPromises()
            await MockStream.latest().emitOpen()
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '1700-0')
            await MockStream.latest().emitEndFrame({ type: 'resync', reason: 'trimmed' })
            jest.useFakeTimers()
            await MockStream.latest().emitStreamEnd()
            await jest.advanceTimersByTimeAsync(10_000)
            await flushPromises()
            jest.useRealTimers()

            expect(getLogEntriesSpy).toHaveBeenCalledTimes(1)
            expect(MockStream.connections).toHaveLength(1)
            expect(logic.values.runConnectionState?.kind).toEqual('connection_failed')
        })

        it('surfaces a failed history re-read once the resynced run is terminal', async () => {
            const getLogEntriesSpy = jest.spyOn(api.tasks.runs, 'getLogEntries').mockRejectedValue({ status: 500 })
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: false })
            await flushPromises()
            await MockStream.latest().emitOpen()
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '1700-0')
            await MockStream.latest().emitEndFrame({ type: 'resync', reason: 'trimmed' })

            jest.useFakeTimers()
            await MockStream.latest().emitClose()
            // Advance past the inter-attempt backoff so every retry runs.
            await jest.advanceTimersByTimeAsync(10_000)
            await flushPromises()
            jest.useRealTimers()

            expect(getLogEntriesSpy).toHaveBeenCalledTimes(MAX_HISTORY_FETCH_ATTEMPTS)
            expect(logic.values.currentRunStatus).toEqual('completed')
            expect(logic.values.runConnectionState?.kind).toEqual('connection_failed')
        })

        it('preserves a known in-flight status when the reconnect reopens the stream', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            logic.actions.handleTerminalStatus({ status: 'in_progress' })
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: false })

            expect(logic.values.currentRunStatus).toEqual('in_progress')
        })

        it('abandons the drop loop when the stream is closed mid-refetch', async () => {
            let resolveGet: (value: unknown) => void = () => {}
            jest.mocked(tasksRunsRetrieve).mockReturnValue(new Promise((resolve) => (resolveGet = resolve)) as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            logic.actions.sseDropped()
            logic.actions.closeSse()

            resolveGet({ status: 'in_progress' })
            await flushPromises()

            expect(logic.values.sseStatus).toEqual('closed')
            expect(logic.values.reconnectAttempt).toEqual(1)
        })

        it('surfaces a retryable error after exhausting the attempt cap', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            // Drive the attempt counter to the cap without an intervening successful open.
            logic.actions.sseReconnecting(MAX_SSE_RECONNECT_ATTEMPTS)

            logic.actions.sseDropped()
            await flushPromises()

            expect(logic.values.sseStatus).toEqual('error')
        })

        it('maps a refetch failure through the HTTP-status table', async () => {
            jest.mocked(tasksRunsRetrieve).mockRejectedValue({ status: 404 })

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            logic.actions.sseDropped()
            await flushPromises()

            expect(logic.values.sseStatus).toEqual('error')
        })
    })

    describe('connection state across runs', () => {
        // A follow-up on a finished run opens a successor with a stream of its own. The finished
        // run's sentinel flag and resume cursor must not carry into it: the flag gates the drop
        // handler, and the cursor addresses a different Redis stream.
        it("opens a successor run on fresh connection state, not the finished run's", async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: false })
            await flushPromises()
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '100-0')
            await MockStream.latest().emitStreamEnd()

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-2', startLatest: false })
            await flushPromises()

            expect(MockStream.latest().options.lastEventId).toBeUndefined()
            await MockStream.latest().emitOpen()

            const opened = MockStream.connections.length
            jest.useFakeTimers()
            await MockStream.latest().emitClose()
            await flushPromises()
            expect(logic.values.sseStatus).toEqual('reconnecting')
            await jest.advanceTimersByTimeAsync(2000)
            expect(MockStream.connections.length).toEqual(opened + 1)
            jest.useRealTimers()
        })

        it('leaves a dead stream closed when a follow-up starts a turn', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', startLatest: false })
            await flushPromises()
            await MockStream.latest().emitMessage(notification('_posthog/run_started', {}), '100-0')
            await MockStream.latest().emitStreamEnd()
            expect(logic.values.sseStatus).toEqual('closed')
            const opened = MockStream.connections.length

            logic.actions.pushHumanMessage('and one more thing')

            expect(MockStream.connections.length).toEqual(opened)
        })
    })

    describe('connection teardown', () => {
        // The keyed log store makes duplicate ingestion idempotent, so correctness no longer depends
        // on closing the exact connection a hot reload orphaned (the old EventSource registry is
        // gone). Teardown still aborts the active fetch so it stops streaming.
        it('aborts the active stream on closeSse', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()

            logic.actions.closeSse()

            expect(source.closed).toEqual(true)
        })

        it('aborts the active stream on reset', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()

            logic.actions.reset()

            expect(source.closed).toEqual(true)
        })
    })

    describe('bootstrapRun', () => {
        it('skips logs/ and opens SSE directly on the fresh-run fast path', async () => {
            const logsSpy = jest.spyOn(api.tasks.runs, 'getLogEntries')

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', justCreatedRun: true })
            await flushPromises()

            expect(logsSpy).not.toHaveBeenCalled()
            expect(MockStream.connections.length).toEqual(1)
            expect(MockStream.latest().options.startLatest).toEqual(false)
        })

        it('opens SSE with start=latest and replays history for a non-terminal run', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                notification('_posthog/run_started', {}) as any,
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'history' } }) as any,
            ])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            expect(logic.values.runStarted).toEqual(true)
            const assistantItem = logic.values.threadItems.find((item) => item.type === 'assistant_message')
            expect(assistantItem?.text).toEqual('history')
            // Without a committed cursor, the stream must replay output that history may not contain yet.
            expect(MockStream.latest().options.startLatest).toEqual(false)
            expect(MockStream.latest().options.lastEventId).toBeUndefined()
        })

        it('replays logs/ and stays read-only for a terminal run', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            expect(logic.values.currentRunStatus).toEqual('completed')
            expect(MockStream.connections.length).toEqual(0)
        })

        it('fetches history exactly once for a terminal run (no terminal reconcile pass)', async () => {
            const logsSpy = jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            expect(logsSpy).toHaveBeenCalledTimes(1)
        })

        it('connects the SSE before reading history and buffers live frames until the snapshot drains', async () => {
            // Connect-first is what closes the seam: a frame the agent emits while the history fetch
            // is in flight is captured by the (already-open) live stream and buffered, not gapped.
            let resolveLogs: (value: unknown) => void = () => {}
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockReturnValue(
                new Promise((resolve) => (resolveLogs = resolve)) as any
            )
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            // The SSE is open before the (still-pending) history fetch resolves.
            expect(MockStream.connections.length).toEqual(1)
            expect(MockStream.latest().options.startLatest).toEqual(false)

            // A live frame arriving now is buffered, not yet rendered.
            await MockStream.latest().emitOpen()
            await MockStream.latest().emitMessage(
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm-live', content: { text: 'live tail' } }),
                '5-0'
            )
            expect(logic.values.threadItems.filter((item) => item.type === 'assistant_message')).toHaveLength(0)

            // Snapshot lands → history renders, then the buffered live tail drains in after it.
            resolveLogs([
                notification('_posthog/run_started', {}) as any,
                sessionUpdate({
                    sessionUpdate: 'agent_message',
                    messageId: 'm-hist',
                    content: { text: 'history' },
                }) as any,
            ])
            await flushPromises()

            expect(
                logic.values.threadItems.filter((item) => item.type === 'assistant_message').map((item) => item.text)
            ).toEqual(['history', 'live tail'])
        })

        test.each([false, true])('deduplicates history without run markers (resumed=%s)', async (resumed) => {
            // The exact keyless-`agent_message` duplication: the same finalized message is delivered
            // live during the fetch AND persisted in the snapshot. The multiset absorbs the live copy.
            let resolveLogs: (value: unknown) => void = () => {}
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockReturnValue(
                new Promise((resolve) => (resolveLogs = resolve)) as any
            )
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                status: 'in_progress',
                state: resumed ? { resume_from_run_id: 'ancestor-run' } : {},
            } as any)

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            await MockStream.latest().emitOpen()

            const overlap = sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'overlap' } })
            await MockStream.latest().emitMessage(overlap, '9-0')

            resolveLogs([overlap])
            await flushPromises()

            expect(
                logic.values.threadItems.filter((item) => item.type === 'assistant_message').map((item) => item.text)
            ).toEqual(['overlap'])
        })

        test.each([
            { name: 'one chunk', ids: ['boot-9'], chunks: ['reply'], legacyEnvelope: false },
            {
                name: 'a chunk range',
                ids: ['boot-9', 'boot-10', 'boot-11'],
                chunks: ['re', 'pl', 'y'],
                legacyEnvelope: false,
            },
            { name: 'an opaque event ID', ids: ['opaque-event'], chunks: ['reply'], legacyEnvelope: false },
            { name: 'a legacy envelope', ids: ['boot-9'], chunks: ['reply'], legacyEnvelope: true },
        ])(
            'reconciles $name compacted in history without dropping the next identical reply',
            async ({ ids, chunks, legacyEnvelope }) => {
                let resolveLogs: (value: unknown) => void = () => {}
                jest.spyOn(api.tasks.runs, 'getLogEntries').mockReturnValue(
                    new Promise((resolve) => (resolveLogs = resolve)) as any
                )
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                await flushPromises()

                for (const [index, eventId] of ids.entries()) {
                    await MockStream.latest().emitMessage({
                        ...notification('session/update', {
                            sessionId: 'session-1',
                            update: {
                                sessionUpdate: 'agent_message_chunk',
                                content: { type: 'text', text: chunks[index] },
                            },
                        }),
                        event_id: eventId,
                    })
                }
                const savedReply = sessionUpdate({
                    sessionUpdate: 'agent_message',
                    content: { type: 'text', text: 'reply' },
                })

                resolveLogs([
                    {
                        ...(legacyEnvelope ? { notification: savedReply.notification } : savedReply),
                        event_id: ids.at(-1),
                        first_event_id: ids[0],
                    },
                ])
                await flushPromises()

                expect(
                    logic.values.threadItems
                        .filter((item) => item.type === 'assistant_message')
                        .map((item) => item.text)
                ).toEqual(['reply'])

                await MockStream.latest().emitMessage({ ...savedReply, event_id: 'boot-12' })
                expect(
                    logic.values.threadItems
                        .filter((item) => item.type === 'assistant_message')
                        .map((item) => item.text)
                ).toEqual(['reply', 'reply'])
            }
        )

        test.each([
            {
                name: 'legacy payloads',
                historyId: undefined,
                firstId: undefined,
                liveIds: [undefined, undefined],
                ancestor: false,
                count: 2,
            },
            {
                name: 'legacy history with live event IDs',
                historyId: undefined,
                firstId: undefined,
                liveIds: ['boot-1', 'boot-2'],
                ancestor: false,
                count: 2,
            },
            {
                name: 'distinct event IDs',
                historyId: 'boot-1',
                firstId: undefined,
                liveIds: ['boot-2', 'boot-3'],
                ancestor: false,
                count: 3,
            },
            {
                name: 'different agent boots',
                historyId: 'boot-1',
                firstId: undefined,
                liveIds: ['other-boot-1'],
                ancestor: false,
                count: 2,
            },
            {
                name: 'a different run',
                historyId: 'boot-1',
                firstId: undefined,
                liveIds: ['boot-1'],
                ancestor: true,
                count: 2,
            },
            {
                name: 'a malformed event range',
                historyId: 'boot-11',
                firstId: 'other-boot-9',
                liveIds: ['boot-10'],
                ancestor: false,
                count: 2,
            },
            {
                name: 'an opaque event range',
                historyId: 'opaque-z',
                firstId: 'opaque-a',
                liveIds: ['opaque-m'],
                ancestor: false,
                count: 2,
            },
        ])(
            'keeps genuine repeated $name at the history seam',
            async ({ historyId, firstId, liveIds, ancestor, count }) => {
                let resolveLogs: (value: unknown) => void = () => {}
                jest.spyOn(api.tasks.runs, 'getLogEntries').mockReturnValue(
                    new Promise((resolve) => (resolveLogs = resolve)) as any
                )
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                    status: 'in_progress',
                    state: ancestor ? { resume_from_run_id: 'ancestor-run' } : {},
                } as any)

                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                await flushPromises()
                await MockStream.latest().emitOpen()

                const repeated = sessionUpdate({
                    sessionUpdate: 'agent_message',
                    messageId: 'm1',
                    content: { text: 'ping' },
                })
                for (const [index, eventId] of liveIds.entries()) {
                    await MockStream.latest().emitMessage({ ...repeated, event_id: eventId }, `${index + 1}-0`)
                }

                resolveLogs([
                    ...(ancestor ? [notification('_posthog/run_started', { runId: 'ancestor-run' })] : []),
                    { ...repeated, event_id: historyId, first_event_id: firstId },
                ])
                await flushPromises()

                expect(
                    logic.values.threadItems
                        .filter((item) => item.type === 'assistant_message')
                        .map((item) => item.text)
                ).toEqual(Array(count).fill('ping'))
            }
        )
    })

    describe('replayOnly viewer (read-only)', () => {
        function mountViewer(streamKey: string): ReturnType<typeof runStreamLogic.build> {
            const viewer = runStreamLogic({ streamKey, replayOnly: true })
            viewer.mount()
            return viewer
        }

        it('replays a terminal run read-only without opening SSE and never thinks', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                notification('_posthog/run_started', {}) as any,
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'done' } }) as any,
            ])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            const viewer = mountViewer('run-ro-terminal')
            viewer.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            expect(viewer.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toEqual('done')
            expect(viewer.values.currentRunStatus).toEqual('completed')
            expect(MockStream.connections.length).toEqual(0)
            expect(viewer.values.isThinking).toEqual(false)
            expect(viewer.values.bootstrapLoading).toEqual(false)

            viewer.unmount()
        })

        it('replays an in-progress snapshot without opening SSE and stays idle', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                notification('_posthog/run_started', {}) as any,
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'partial' } }) as any,
            ])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            const viewer = mountViewer('run-ro-inprogress')
            viewer.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-2' })
            await flushPromises()

            expect(viewer.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toEqual('partial')
            // run_started replayed, but a read-only snapshot never streams and never spins the indicator.
            expect(MockStream.connections.length).toEqual(0)
            expect(viewer.values.streamPhase).toEqual('idle')
            expect(viewer.values.isThinking).toEqual(false)

            viewer.unmount()
        })

        it('folds the snapshot only once across a re-bootstrap of the shared instance', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm1', content: { text: 'once' } }) as any,
            ])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            const viewer = mountViewer('run-ro-idempotent')
            viewer.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-3' })
            await flushPromises()
            // A second mounted viewer of the same run re-bootstraps the shared keyed instance.
            viewer.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-3' })
            await flushPromises()

            expect(viewer.values.threadItems.filter((item) => item.type === 'assistant_message')).toHaveLength(1)

            viewer.unmount()
        })

        it('retries the snapshot then surfaces the connection-failed banner (not an inline error), no SSE', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)
            const getLogEntriesSpy = jest.spyOn(api.tasks.runs, 'getLogEntries').mockRejectedValue({ status: 500 })

            jest.useFakeTimers()
            const viewer = mountViewer('run-ro-error')
            viewer.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-4' })
            // Advance past the inter-attempt backoff so every retry runs and the terminal state lands.
            await jest.advanceTimersByTimeAsync(10_000)
            await flushPromises()

            expect(getLogEntriesSpy).toHaveBeenCalledTimes(MAX_HISTORY_FETCH_ATTEMPTS)
            // The failure drives the footer banner via `runConnectionState`, not a spammy inline error item.
            expect(viewer.values.runConnectionState?.kind).toEqual('connection_failed')
            expect(viewer.values.threadItems.some((item) => item.type === 'error')).toEqual(false)
            expect(MockStream.connections.length).toEqual(0)
            expect(viewer.values.bootstrapLoading).toEqual(false)

            jest.useRealTimers()
            viewer.unmount()
        })

        it('keys read-only instances apart from a live stream of the same run', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                sessionUpdate({
                    sessionUpdate: 'agent_message',
                    messageId: 'm1',
                    content: { text: 'replayed' },
                }) as any,
            ])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            const live = runStreamLogic({ streamKey: 'run-shared' })
            live.mount()
            const viewer = mountViewer('run-shared')

            // Same streamKey, but the read-only `replay:` namespace resolves a distinct instance.
            expect(viewer).not.toBe(live)

            viewer.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-5' })
            await flushPromises()

            // The replay folds into the viewer only; the live instance is untouched — streaming can't bleed in.
            expect(viewer.values.threadItems.find((item) => item.type === 'assistant_message')?.text).toEqual(
                'replayed'
            )
            expect(live.values.threadItems).toHaveLength(0)

            viewer.unmount()
            live.unmount()
        })
    })

    describe('wire frame parsing through the SSE reader', () => {
        it.each(['turn completion', 'connection close', 'reset'])(
            'batches live text safely across %s',
            async (ending) => {
                logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
                await flushPromises()
                const source = MockStream.latest()
                await source.emitOpen()
                const log = logic.values.log
                await source.emitMessage(
                    sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'Hello ' } })
                )
                await source.emitMessage(
                    sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { text: 'world' } })
                )
                expect(logic.values.log).toBe(log)
                if (ending === 'reset') {
                    logic.actions.reset()
                    expect(logic.values.log.entries).toHaveLength(0)
                    return
                }
                if (ending === 'connection close') {
                    logic.actions.closeSse()
                } else {
                    await source.emitMessage(notification('_posthog/turn_complete', {}))
                    expect(logic.values.turnComplete).toBe(true)
                }
                expect(logic.values.threadItems.some((item) => item.text === 'Hello world')).toBe(true)
            }
        )

        it('reads the snake_case error_message off task_run_state frames', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()
            await source.emitOpen()

            await source.emitMessage({
                type: 'task_run_state',
                run_id: 'run-1',
                task_id: 'task-1',
                status: 'failed',
                error_message: 'sandbox exploded',
            })

            expect(logic.values.currentRunStatus).toEqual('failed')
            expect(source.closed).toEqual(true)
        })

        it('keeps the stream open for non-terminal task_run_state frames', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()
            await source.emitOpen()

            await source.emitMessage({ type: 'task_run_state', status: 'in_progress', error_message: null })

            expect(logic.values.currentRunStatus).toEqual('in_progress')
            expect(source.closed).toEqual(false)
        })

        it('ignores unrecognized frame types', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()
            await source.emitOpen()

            await source.emitMessage({ type: 'telemetry_v2', payload: { value: 1 } })

            expect(logic.values.threadItems).toEqual([])
            expect(logic.values.log.entries).toHaveLength(0)
        })
    })

    describe('_posthog/progress handling', () => {
        const undeliveredFollowup = notification('_posthog/progress', {
            step: 'followup_delivery',
            status: 'failed',
            label: "Couldn't deliver your message",
            group: 'followup-delivery:m1',
            detail: 'send_followup failed',
        })

        it('leaves an undelivered send where it was drawn instead of below the turns that follow', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                logic.actions.pushHumanMessage('never arrived')
                logic.actions.ingestAcpFrame(undeliveredFollowup)
                logic.actions.pushHumanMessage('arrived')
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'arrived' }))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm9', content: { text: 'answer' } })
                )
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems
                    .filter((item) => item.type !== 'turn_separator')
                    .map((item) => [item.type, item.text ?? item.errorMessage])
            ).toEqual([
                ['human_message', 'never arrived'],
                ['error', 'send_followup failed'],
                ['human_message', 'arrived'],
                ['assistant_message', 'answer'],
            ])
        })

        it('gives a retry of an undelivered send its own bubble above the answer', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
                logic.actions.pushHumanMessage('try again')
                logic.actions.ingestAcpFrame(undeliveredFollowup)
                logic.actions.pushHumanMessage('try again')
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'try again' }))
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'agent_message', messageId: 'm9', content: { text: 'answer' } })
                )
            }).toFinishAllListeners()

            expect(
                logic.values.threadItems
                    .filter((item) => item.type !== 'turn_separator')
                    .map((item) => [item.type, item.text ?? item.errorMessage])
            ).toEqual([
                ['human_message', 'try again'],
                ['error', 'send_followup failed'],
                ['human_message', 'try again'],
                ['assistant_message', 'answer'],
            ])
        })

        it('folds a failed follow-up delivery into the preceding error card', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('session/update', {
                        update: {
                            sessionUpdate: 'error',
                            errorType: 'agent_error',
                            message: 'The agent stopped before completing this request: Model at capacity.',
                        },
                    })
                )
                logic.actions.ingestAcpFrame(notification('_posthog/error', { message: 'Model at capacity.' }))
                logic.actions.ingestAcpFrame(
                    notification('_posthog/progress', {
                        step: 'followup_delivery',
                        status: 'failed',
                        label: "Couldn't deliver your message",
                        group: 'followup-delivery:m1',
                        detail: 'send_followup failed: Model at capacity.',
                    })
                )
            })
            expect(logic.values.threadItems).toEqual([
                {
                    id: 'error-0',
                    type: 'error',
                    errorMessage: 'Model at capacity.',
                    variant: 'error',
                    undeliveredMessage: true,
                },
            ])
        })

        it('folds an earlier undelivered follow-up into the error that arrives after it', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/progress', {
                        step: 'followup_delivery',
                        status: 'failed',
                        label: "Couldn't deliver your message",
                        group: 'followup-delivery:m3',
                        detail: 'send_followup failed: Internal error: bad model',
                    })
                )
                logic.actions.ingestAcpFrame(
                    notification('session/update', {
                        update: { sessionUpdate: 'agent_message', content: { type: 'text', text: 'bad model' } },
                    })
                )
                logic.actions.ingestAcpFrame(
                    notification('session/update', {
                        update: {
                            sessionUpdate: 'error',
                            errorType: 'agent_error',
                            message: 'Internal error: bad model',
                        },
                    })
                )
            })
            expect(logic.values.threadItems.filter((item) => item.type === 'error')).toEqual([
                {
                    id: 'error-1',
                    type: 'error',
                    errorMessage: 'Internal error: bad model',
                    variant: 'error',
                    undeliveredMessage: true,
                },
            ])
        })

        it('gives an error the trace id of the turn that completes after it, and none when no turn completes', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', { traceId: 'trace-earlier' }))
                logic.actions.ingestAcpFrame(notification('_posthog/error', { message: 'mid-run' }))
                logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', { traceId: 'trace-of-error' }))
                logic.actions.ingestAcpFrame(
                    notification('session/update', {
                        update: { sessionUpdate: 'user_message_chunk', content: { type: 'text', text: 'again' } },
                    })
                )
                logic.actions.ingestAcpFrame(notification('_posthog/error', { message: 'stopped' }))
            })
            const errors = logic.values.threadItems.filter((item) => item.type === 'error')
            expect(errors.map((item) => logic.values.errorTraceIds.get(item.id))).toEqual(['trace-of-error', undefined])
        })

        it('turns a failed follow-up delivery on a run without an error into its own card', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/progress', {
                        step: 'followup_delivery',
                        status: 'failed',
                        label: "Couldn't deliver your message",
                        group: 'followup-delivery:m2',
                        detail: 'There is an issue with the selected model.',
                    })
                )
            })
            expect(logic.values.threadItems).toEqual([
                {
                    id: 'error-0',
                    type: 'error',
                    errorMessage: 'There is an issue with the selected model.',
                    variant: 'undelivered',
                    undeliveredMessage: true,
                },
            ])
        })

        it('renders the emitter label as current progress and stores a progress thread item', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/progress', {
                        sessionId: 's',
                        step: 'wizard',
                        status: 'in_progress',
                        label: 'Running PostHog setup wizard',
                        group: 'setup:run-1',
                    })
                )
            }).toMatchValues({ currentProgress: 'Running PostHog setup wizard' })

            expect(logic.values.threadItems).toEqual([
                {
                    id: 'progress-setup:run-1',
                    type: 'progress',
                    progressGroup: 'setup:run-1',
                    progressSteps: [
                        {
                            key: 'wizard',
                            status: 'in_progress',
                            label: 'Running PostHog setup wizard',
                        },
                    ],
                },
            ])
        })

        it('coalesces setup progress into one visible activity', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/progress', {
                        sessionId: 's',
                        step: 'sandbox',
                        status: 'in_progress',
                        label: 'Setting up sandbox',
                        group: 'setup:run-1',
                    })
                )
                logic.actions.ingestAcpFrame(
                    notification('_posthog/progress', {
                        sessionId: 's',
                        step: 'sandbox',
                        status: 'completed',
                        label: 'Set up sandbox',
                        group: 'setup:run-1',
                    })
                )
                logic.actions.ingestAcpFrame(
                    notification('_posthog/progress', {
                        sessionId: 's',
                        step: 'clone',
                        status: 'in_progress',
                        label: 'Cloning repository',
                        group: 'setup:run-1',
                    })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toEqual([
                {
                    id: 'progress-setup:run-1',
                    type: 'progress',
                    progressGroup: 'setup:run-1',
                    progressSteps: [
                        {
                            key: 'sandbox',
                            status: 'completed',
                            label: 'Set up sandbox',
                        },
                        {
                            key: 'clone',
                            status: 'in_progress',
                            label: 'Cloning repository',
                        },
                    ],
                },
            ])

            logic.actions.ingestAcpFrame(
                notification('_posthog/progress', {
                    step: 'clone',
                    status: 'failed',
                    label: 'Repository clone failed',
                    group: 'setup:run-1',
                })
            )
            logic.actions.ingestAcpFrame(
                notification('_posthog/progress', {
                    step: 'preview',
                    status: 'in_progress',
                    label: 'Starting preview',
                    group: 'setup:run-1',
                })
            )
            expect(logic.values.threadItems).toEqual([
                expect.objectContaining({
                    progressSteps: [
                        { key: 'sandbox', status: 'completed', label: 'Set up sandbox' },
                        { key: 'clone', status: 'failed', label: 'Repository clone failed' },
                        { key: 'preview', status: 'in_progress', label: 'Starting preview' },
                    ],
                }),
            ])
        })

        it('clears currentProgress when a step finishes so the milestone label never sticks as live status', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/progress', {
                        sessionId: 's',
                        step: 'agent',
                        status: 'in_progress',
                        label: 'Starting agent',
                        group: 'setup:run-1',
                    })
                )
            }).toFinishAllListeners()

            expect(logic.values.currentProgress).toEqual('Starting agent')

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/progress', {
                        sessionId: 's',
                        step: 'agent',
                        status: 'completed',
                        label: 'Started agent',
                        group: 'setup:run-1',
                    })
                )
            }).toFinishAllListeners()

            expect(logic.values.currentProgress).toBeNull()
        })

        it('falls back to detail when label is absent', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/progress', { sessionId: 's', detail: 'PostHog/posthog @ master' })
                )
            }).toMatchValues({ currentProgress: 'PostHog/posthog @ master' })

            expect(logic.values.threadItems).toEqual([])
        })
    })

    describe('history pages', () => {
        const page = (
            entries: StoredLogEntry[],
            offset: number,
            count: number,
            preamble = 0,
            turnsBefore = 0,
            origin = 'run-1'
        ): HistoryPage => ({ entries, offset, count, preamble, turnsBefore, origin, indexed: true })
        const turn = (text: string, eventId: string): StoredLogEntry => ({
            ...sessionUpdate({ sessionUpdate: 'user_message_chunk', content: { type: 'text', text } }),
            event_id: eventId,
        })
        const reply = (text: string, eventId: string): StoredLogEntry => ({
            ...sessionUpdate({ sessionUpdate: 'agent_message', content: { type: 'text', text } }),
            event_id: eventId,
        })
        const texts = (items: ThreadItem[]): string[] =>
            items.flatMap((item) => ('text' in item && typeof item.text === 'string' ? [item.text] : []))
        const isHuman = (item: ThreadItem): boolean => item.type === 'human_message'

        it.each(logPageFixtures.cases)(
            'shows page by page what the full log shows: $name',
            async ({ parts, pages }) => {
                const log = parts.flat() as unknown as StoredLogEntry[]
                const runId = String(
                    log.findLast((entry) => entry.notification.method === '_posthog/run_started')?.notification.params
                        ?.runId
                )
                const olderPages = new Map(pages.slice(1).map((older, index) => [pages[index].offset, older]))
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                    status: 'completed',
                    state: parts.length > 1 ? { resume_from_run_id: 'run-1' } : {},
                } as unknown as TaskRunDetailDTOApi)
                jest.spyOn(api.tasks.runs, 'getLogPage').mockImplementation(async (_taskId, _runId, options) => {
                    const golden =
                        options.tailBytes === undefined
                            ? undefined
                            : options.before === undefined
                              ? pages[0]
                              : olderPages.get(options.before)
                    return golden
                        ? {
                              entries: golden.entries,
                              offset: golden.offset,
                              count: golden.count,
                              preamble: golden.preamble,
                              turnsBefore: golden.turns_before,
                              origin: 'run-1',
                              indexed: true,
                          }
                        : {
                              entries: log,
                              offset: 0,
                              count: log.length,
                              preamble: 0,
                              turnsBefore: 0,
                              origin: '',
                              indexed: false,
                          }
                })
                const full = runStreamLogic({ streamKey: 'full-read' })
                const paged = runStreamLogic({ streamKey: 'paged-read' })
                full.mount()
                paged.mount()
                try {
                    full.actions.bootstrapRun({ taskId: 'task-1', runId })
                    paged.actions.bootstrapRun({ taskId: 'task-1', runId, pagedHistory: true })
                    await flushPromises()
                    const fullItems = full.values.threadItems
                    const fullTurns = new Map(fullItems.filter(isHuman).map((item, index) => [item.id, index]))
                    for (;;) {
                        const shown = paged.values.threadItems
                        expect(shown).toEqual(fullItems.slice(fullItems.length - shown.length))
                        expect(shown.filter(isHuman).map((_, index) => paged.values.historyTurnBase + index)).toEqual(
                            shown.filter(isHuman).map((item) => fullTurns.get(item.id))
                        )
                        expect([
                            paged.values.currentMode,
                            paged.values.contextUsage,
                            paged.values.pendingPermissionRequest,
                        ]).toEqual([
                            full.values.currentMode,
                            full.values.contextUsage,
                            full.values.pendingPermissionRequest,
                        ])
                        if (paged.values.olderHistoryState !== 'idle') {
                            break
                        }
                        const notebookThread = await readFullThread('paged-read')
                        expect(notebookThread?.threadItems).toEqual(fullItems)
                        paged.actions.loadOlderHistory()
                        await flushPromises()
                    }
                    expect([paged.values.olderHistoryState, paged.values.threadItems]).toEqual(['none', fullItems])
                    expect(readFullThread('paged-read')).toBeNull()
                } finally {
                    full.unmount()
                    paged.unmount()
                }
            }
        )

        it('loads an older page in front of the thread without changing the rows, sends or mode it already shows', async () => {
            const mode = (modeId: string, eventId: string): StoredLogEntry => ({
                ...sessionUpdate({ sessionUpdate: 'current_mode_update', currentModeId: modeId }),
                event_id: eventId,
            })
            jest.spyOn(api.tasks.runs, 'getLogPage').mockImplementation(async (_taskId, _runId, options) =>
                options.before === undefined
                    ? page(
                          [
                              notification('_posthog/run_started', { runId: 'run-1' }),
                              mode('plan', 'b-3m'),
                              turn('latest question', 'b-3'),
                              reply('latest answer', 'b-4'),
                          ],
                          3,
                          5,
                          1,
                          1
                      )
                    : page([mode('default', 'b-0m'), turn('older question', 'b-1'), reply('older answer', 'b-2')], 0, 5)
            )

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', pagedHistory: true })
            await flushPromises()
            await MockStream.latest().emitOpen()
            await MockStream.latest().emitMessage(reply('stale backlog', 'b-1x'), 'log-0')
            await MockStream.latest().emitMessage(reply('live answer', 'b-5'), 'b-5')
            logic.actions.pushHumanMessage('older question')
            const shown = logic.values.threadItems.map((item) => item.id)
            expect([logic.values.olderHistoryState, logic.values.historyTurnBase]).toEqual(['idle', 1])

            const dispatched: string[] = []
            const store = getContext().store
            const dispatch = store.dispatch
            store.dispatch = ((action: { type: string }) => {
                dispatched.push(action.type)
                return dispatch(action)
            }) as typeof store.dispatch
            try {
                logic.actions.loadOlderHistory()
                await flushPromises()
            } finally {
                store.dispatch = dispatch
            }

            expect(dispatched).not.toContain(logic.actionTypes.setCurrentMode)
            expect(texts(logic.values.threadItems)).toEqual([
                'older question',
                'older answer',
                'latest question',
                'latest answer',
                'live answer',
                'older question',
            ])
            expect(logic.values.threadItems.slice(-shown.length).map((item) => item.id)).toEqual(shown)
            expect([logic.values.olderHistoryState, logic.values.historyTurnBase, logic.values.currentMode]).toEqual([
                'none',
                0,
                'plan',
            ])
        })

        it('reads only the entries after the loaded log when the stream reconnects', async () => {
            jest.useFakeTimers()
            try {
                const started = notification('_posthog/run_started', { runId: 'run-1' })
                const reads: string[] = []
                const pages: Record<string, HistoryPage> = {
                    latest: page([started, turn('b', 'e-3'), reply('b', 'e-4')], 3, 5, 1, 1),
                    'before:3': page([started, turn('a', 'e-1'), reply('a', 'e-2')], 0, 5),
                    'start:5': page(
                        [
                            reply('c', 'e-5'),
                            { ...notification('_posthog/user_message', { content: 'd' }), event_id: 'e-6' },
                            turn('d', 'e-7'),
                        ],
                        5,
                        8
                    ),
                }
                jest.spyOn(api.tasks.runs, 'getLogPage').mockImplementation(async (_taskId, _runId, options) => {
                    const key =
                        options.start !== undefined
                            ? `start:${options.start}`
                            : options.before !== undefined
                              ? `before:${options.before}`
                              : 'latest'
                    reads.push(key)
                    return pages[key]
                })

                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', pagedHistory: true })
                await flushPromises()
                await MockStream.latest().emitOpen()
                logic.actions.loadOlderHistory()
                await flushPromises()
                await MockStream.latest().emitMessage(reply('c', 'e-5'), '105-0')
                logic.actions.pushHumanMessage('d')
                const sent = logic.values.threadItems.findLast(isHuman)?.id
                await MockStream.latest().emitClose()
                await jest.advanceTimersByTimeAsync(SSE_RECONNECT_BASE_DELAY_MS)
                await MockStream.latest().emitMessage(reply('b', 'e-4'), '104-0')
                await MockStream.latest().emitOpen()

                expect(reads).toEqual(['latest', 'before:3', 'start:5'])
                expect(texts(logic.values.threadItems)).toEqual(['a', 'a', 'b', 'b', 'c', 'd'])
                expect(logic.values.threadItems.findLast(isHuman)?.id).toEqual(sent)
                expect(logic.values.olderHistoryState).toEqual('none')
            } finally {
                jest.useRealTimers()
            }
        })

        it('shows a live answer once when an older page also holds it', async () => {
            jest.useFakeTimers()
            try {
                const started = notification('_posthog/run_started', { runId: 'run-1' })
                jest.spyOn(api.tasks.runs, 'getLogPage').mockImplementation(async (_taskId, _runId, options) =>
                    options.before === undefined
                        ? page([started, turn('b', 'e-3'), reply('b', 'e-4')], 3, 5, 1, 1)
                        : page([started, turn('a', 'e-1'), reply('a', 'e-2')], 0, 5)
                )
                logic.actions.bootstrapRun({
                    taskId: 'task-1',
                    runId: 'run-1',
                    justCreatedRun: true,
                    pagedHistory: true,
                })
                await flushPromises()
                await MockStream.latest().emitMessage(turn('a', 'e-1'), '101-0')
                await MockStream.latest().emitMessage(reply('a', 'e-2'), '102-0')
                await MockStream.latest().emitClose()
                await jest.advanceTimersByTimeAsync(SSE_RECONNECT_BASE_DELAY_MS)
                await MockStream.latest().emitOpen()
                logic.actions.loadOlderHistory()
                await jest.advanceTimersByTimeAsync(0)

                expect(texts(logic.values.threadItems)).toEqual(['a', 'a', 'b', 'b'])
                const ids = logic.values.threadItems.map((item) => item.id)
                expect(new Set(ids).size).toEqual(ids.length)
            } finally {
                jest.useRealTimers()
            }
        })

        it('reads the latest turns again when the chain no longer starts at the same run', async () => {
            jest.useFakeTimers()
            try {
                const started = notification('_posthog/run_started', { runId: 'run-1' })
                const reads: string[] = []
                jest.spyOn(api.tasks.runs, 'getLogPage').mockImplementation(async (_taskId, _runId, options) => {
                    reads.push(
                        options.start !== undefined
                            ? `start:${options.start}`
                            : options.before !== undefined
                              ? `before:${options.before}`
                              : 'latest'
                    )
                    return reads.length === 1
                        ? page([started, turn('b', 'e-3'), reply('b', 'e-4')], 3, 5, 1, 1)
                        : page([started, turn('b', 'e-3'), reply('b', 'e-4'), reply('c', 'e-5')], 2, 5, 1, 1, 'run-0')
                })

                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', pagedHistory: true })
                await flushPromises()
                await MockStream.latest().emitOpen()
                await MockStream.latest().emitClose()
                await jest.advanceTimersByTimeAsync(SSE_RECONNECT_BASE_DELAY_MS)
                await MockStream.latest().emitOpen()

                expect(reads).toEqual(['latest', 'before:3', 'start:5', 'latest'])
                expect(texts(logic.values.threadItems)).toEqual(['b', 'b', 'c'])
                expect(logic.values.olderHistoryState).toEqual('idle')
            } finally {
                jest.useRealTimers()
            }
        })

        it('finishes an older page that loads while a finished run continues in a successor', async () => {
            const started = notification('_posthog/run_started', { runId: 'run-1' })
            let release: (older: HistoryPage) => void = () => {}
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed', state: {} } as TaskRunDetailDTOApi)
            jest.spyOn(api.tasks.runs, 'getLogPage').mockImplementation((_taskId, _runId, options) =>
                options.before === undefined
                    ? Promise.resolve(page([started, turn('b', 'e-3'), reply('b', 'e-4')], 3, 5, 1, 1))
                    : new Promise((resolve) => {
                          release = resolve
                      })
            )
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', pagedHistory: true })
            await flushPromises()
            logic.actions.loadOlderHistory()
            await flushPromises()

            logic.actions.startOptimisticResume('continue')
            logic.actions.attachOptimisticResume('task-1', {
                id: 'run-2',
                status: 'queued',
                state: { resume_from_run_id: 'run-1' },
            } as unknown as TaskRunDetailDTOApi)
            release(page([started, turn('a', 'e-1'), reply('a', 'e-2')], 0, 5))
            await flushPromises()

            expect(logic.values.olderHistoryState).toEqual('none')
            expect(texts(logic.values.threadItems)).toEqual(['a', 'a', 'b', 'b', 'continue'])
        })
    })

    describe('_posthog/usage_update handling', () => {
        it('folds the Codex split frames (used + cost, then breakdown) into contextUsage', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/usage_update', {
                        used: { inputTokens: 100, outputTokens: 20 },
                        cost: { amount: 0.42, currency: 'USD' },
                    })
                )
                logic.actions.ingestAcpFrame(
                    notification('_posthog/usage_update', { breakdown: { systemPrompt: 10, tools: 5 } })
                )
            }).toFinishAllListeners()

            expect(logic.values.contextUsage?.tokens).toEqual({ inputTokens: 100, outputTokens: 20 })
            expect(logic.values.contextUsage?.cost).toEqual(0.42)
            expect(logic.values.contextUsage?.breakdown).toEqual({ systemPrompt: 10, tools: 5 })
        })

        it('folds the Claude combined frame (used + numeric cost + breakdown) into contextUsage', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/usage_update', {
                        used: { inputTokens: 5000, outputTokens: 600 },
                        cost: 0.18,
                        breakdown: { conversation: 9000 },
                    })
                )
            }).toFinishAllListeners()

            expect(logic.values.contextUsage?.tokens).toEqual({ inputTokens: 5000, outputTokens: 600 })
            expect(logic.values.contextUsage?.cost).toEqual(0.18)
            expect(logic.values.contextUsage?.breakdown).toEqual({ conversation: 9000 })
        })

        it('lands the numeric used/size aggregate from a session/update-framed usage_update', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'usage_update',
                        used: 168000,
                        size: 200000,
                        cost: { amount: 1.2, currency: 'USD' },
                    })
                )
            }).toFinishAllListeners()

            expect(logic.values.contextUsage?.used).toEqual(168000)
            expect(logic.values.contextUsage?.size).toEqual(200000)
            expect(logic.values.contextUsage?.cost).toEqual(1.2)
            // The aggregate must not be misrouted into a thread item.
            expect(logic.values.threadItems).toEqual([])
        })

        it('merges the aggregate ring numbers with the ext-notification tokens/breakdown', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/usage_update', {
                        used: { inputTokens: 100 },
                        breakdown: { tools: 5 },
                    })
                )
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'usage_update', used: 12000, size: 200000 })
                )
            }).toFinishAllListeners()

            expect(logic.values.contextUsage).toEqual({
                tokens: { inputTokens: 100 },
                breakdown: { tools: 5 },
                used: 12000,
                size: 200000,
            })
        })

        it('lands the folded usage of a replayed history', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed', state: {} } as any)
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                notification('_posthog/usage_update', { used: { inputTokens: 100 }, breakdown: { tools: 5 } }),
                sessionUpdate({ sessionUpdate: 'usage_update', used: 9000, size: 200000 }),
                notification('_posthog/usage_update', { used: { inputTokens: 250 } }),
                sessionUpdate({ sessionUpdate: 'usage_update', used: 12000, size: 200000 }),
            ] as any)

            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            }).toFinishAllListeners()

            expect(logic.values.contextUsage).toEqual({
                tokens: { inputTokens: 250 },
                breakdown: { tools: 5 },
                used: 12000,
                size: 200000,
            })
        })
    })

    describe('_posthog/status + compact_boundary inline items', () => {
        it('pushes a status item for an in-progress compaction', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/status', { status: 'compacting' }))
            }).toFinishAllListeners()

            const item = logic.values.threadItems.find((i) => i.type === 'status')
            expect(item).toEqual(expect.objectContaining({ type: 'status', status: 'compacting', isComplete: false }))
        })

        it('pushes nothing for a completed compaction status', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/status', { status: 'compacting', isComplete: true })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toEqual([])
        })

        it('pushes a compact_boundary item carrying trigger/preTokens/contextSize', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/compact_boundary', {
                        trigger: 'auto',
                        preTokens: 168000,
                        contextSize: 54000,
                    })
                )
            }).toFinishAllListeners()

            const item = logic.values.threadItems.find((i) => i.type === 'compact_boundary')
            expect(item).toEqual(
                expect.objectContaining({
                    type: 'compact_boundary',
                    trigger: 'auto',
                    preTokens: 168000,
                    contextSize: 54000,
                })
            )
        })

        it('clears the in-progress compaction spinner once compaction completes', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/status', { status: 'compacting' }))
                logic.actions.ingestAcpFrame(
                    notification('_posthog/status', { status: 'compacting', isComplete: true })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems.filter((i) => i.type === 'status')).toEqual([])
        })

        it('replaces the in-progress spinner with the compact_boundary divider', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/status', { status: 'compacting' }))
                logic.actions.ingestAcpFrame(notification('_posthog/compact_boundary', { trigger: 'auto' }))
            }).toFinishAllListeners()

            const items = logic.values.threadItems
            expect(items.some((i) => i.type === 'status')).toBe(false)
            expect(items.some((i) => i.type === 'compact_boundary')).toBe(true)
        })
    })

    it('keeps the text of an extension notice on its status item', async () => {
        await expectLogic(logic, () => {
            logic.actions.ingestAcpFrame(
                notification('_posthog/status', {
                    status: 'extension_notice',
                    isComplete: true,
                    message: 'lint.ts failed during tool_call: crashed',
                })
            )
        }).toFinishAllListeners()

        expect(logic.values.threadItems).toEqual([
            expect.objectContaining({
                type: 'status',
                status: 'extension_notice',
                message: 'lint.ts failed during tool_call: crashed',
            }),
        ])
    })

    describe('/clear inline items', () => {
        it('replaces the in-progress clearing spinner with the conversation_cleared divider', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/status', { status: 'clearing' }))
                logic.actions.ingestAcpFrame(notification('_posthog/conversation_cleared', { sessionId: 'sess_new' }))
                logic.actions.ingestAcpFrame(notification('_posthog/status', { status: 'clearing', isComplete: true }))
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toEqual([expect.objectContaining({ type: 'conversation_cleared' })])
        })

        it('reports a failed clear in place of the spinner, since no boundary follows it', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/status', { status: 'clearing' }))
                logic.actions.ingestAcpFrame(
                    notification('_posthog/status', {
                        status: 'clearing_failed',
                        error: 'Conversation clear timed out after 30000ms',
                    })
                )
            }).toFinishAllListeners()

            expect(logic.values.threadItems).toEqual([
                expect.objectContaining({
                    type: 'status',
                    status: 'clearing_failed',
                    isComplete: true,
                    errorMessage: 'Conversation clear timed out after 30000ms',
                }),
            ])
        })
    })

    describe('_posthog/task_notification inline item', () => {
        it('pushes a task_notification item carrying status + summary', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/task_notification', {
                        status: 'completed',
                        summary: 'Analysis written to report.md',
                    })
                )
            }).toFinishAllListeners()

            const item = logic.values.threadItems.find((i) => i.type === 'task_notification')
            expect(item).toEqual(
                expect.objectContaining({
                    type: 'task_notification',
                    status: 'completed',
                    summary: 'Analysis written to report.md',
                })
            )
        })
    })

    describe('_posthog/turn_suggestion', () => {
        const suggestionParams = {
            turnIndex: 0,
            kind: 'scout',
            intent: 'metric_state',
            confidence: 0.9,
            title: 'Get this in Slack every week',
            description: 'A scout runs this analysis again every week and posts the results to Slack.',
            scout: { displayName: 'Weekly signups', description: '', body: '# Weekly signups', cadence: 'weekly' },
        }
        const askAndOffer = (): void => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'How many signups?' }))
            logic.actions.ingestAcpFrame(notification('_posthog/turn_suggestion', suggestionParams))
        }

        it('shows the newest valid offer and drops it on reset', async () => {
            await expectLogic(logic, () => {
                askAndOffer()
                logic.actions.ingestAcpFrame(
                    notification('_posthog/turn_suggestion', { kind: 'notebook', turnIndex: 0 })
                )
            }).toFinishAllListeners()

            expect(logic.values.turnSuggestion).toMatchObject({ kind: 'scout', scout: { cadence: 'weekly' } })

            const shown = logic.values.turnSuggestion
            logic.actions.ingestAcpFrame(
                notification('session/update', {
                    update: { sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: 'More' } },
                })
            )
            expect(logic.values.turnSuggestion).toBe(shown)

            logic.actions.reset()
            expect(logic.values.turnSuggestion).toBeNull()
        })

        it('closes the offer when the conversation moves on and ignores frames for a passed turn', async () => {
            await expectLogic(logic, askAndOffer).toFinishAllListeners()
            expect(logic.values.turnSuggestion).toMatchObject({ kind: 'scout' })

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/user_message', { content: 'And last month?' }))
            }).toFinishAllListeners()
            expect(logic.values.turnSuggestion).toBeNull()

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/turn_suggestion', suggestionParams))
            }).toFinishAllListeners()
            expect(logic.values.turnSuggestion).toBeNull()

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/turn_suggestion', { ...suggestionParams, turnIndex: 1 })
                )
            }).toFinishAllListeners()
            expect(logic.values.turnSuggestion).toMatchObject({ turnIndex: 1 })
        })

        it.each([
            { outcome: 'accepted', acceptedHere: true, shown: true, muted: false },
            { outcome: 'accepted', acceptedHere: false, shown: false, muted: false },
            { outcome: 'dismissed', acceptedHere: false, shown: false, muted: true },
        ] as const)(
            'an $outcome frame (accepted in this tab: $acceptedHere) leaves the card shown: $shown, mutes: $muted',
            async ({ outcome, acceptedHere, shown, muted }) => {
                await expectLogic(logic, () => {
                    askAndOffer()
                    if (acceptedHere) {
                        logic.actions.markTurnSuggestionAccepted(0)
                    }
                    logic.actions.ingestAcpFrame(
                        notification('_posthog/turn_suggestion_resolved', { turnIndex: 0, outcome })
                    )
                }).toFinishAllListeners()

                expect(logic.values.turnSuggestion !== null).toBe(shown)
                expect(logic.values.turnSuggestionsMuted).toBe(muted)
            }
        )

        it.each([
            ['the ledger resolved the turn', { muted: false, resolvedTurns: [0] }, null],
            ['the ledger is muted', { muted: true, resolvedTurns: [] }, null],
            ['this tab dismissed it before the ledger loaded', null, 'dismissed'],
            [
                'this tab dismissed it and the ledger read landed after',
                { muted: false, resolvedTurns: [] },
                'dismissed',
            ],
        ] as const)('hides the offer when %s', async (_label, ledger, localOutcome) => {
            await expectLogic(logic, askAndOffer).toFinishAllListeners()
            if (localOutcome) {
                logic.actions.recordTurnSuggestionOutcome(0, localOutcome)
            }
            if (ledger) {
                logic.actions.setTurnSuggestionLedger({
                    taskId: 'task-1',
                    ...ledger,
                    resolvedTurns: [...ledger.resolvedTurns],
                })
            }

            expect(logic.values.turnSuggestion).toBeNull()
        })

        it('reads the server ledger once per task when the first offer arrives', async () => {
            jest.mocked(turnSuggestionsStateRetrieve).mockResolvedValue({ muted: false, resolved_turns: [0] })

            await expectLogic(logic, () => {
                askAndOffer()
                logic.actions.ingestAcpFrame(notification('_posthog/turn_suggestion', suggestionParams))
            }).toFinishAllListeners()

            expect(turnSuggestionsStateRetrieve).toHaveBeenCalledTimes(1)
            expect(turnSuggestionsStateRetrieve).toHaveBeenCalledWith('997', { task_id: 'task-1' })
            expect(logic.values.turnSuggestion).toBeNull()
        })

        it('rereads the ledger when the tab returns, so a card resolved in another tab closes', async () => {
            jest.mocked(turnSuggestionsStateRetrieve).mockResolvedValueOnce({ muted: false, resolved_turns: [] })
            await expectLogic(logic, () => askAndOffer()).toDispatchActions(['setTurnSuggestionLedger'])
            expect(logic.values.turnSuggestion).toMatchObject({ turnIndex: 0 })

            jest.mocked(turnSuggestionsStateRetrieve).mockResolvedValueOnce({ muted: false, resolved_turns: [0] })
            await expectLogic(logic, () => {
                document.dispatchEvent(new Event('visibilitychange'))
            }).toDispatchActions(['loadTurnSuggestionLedger', 'setTurnSuggestionLedger'])

            expect(logic.values.turnSuggestion).toBeNull()
        })

        it('ignores an older ledger read that lands after a newer one', async () => {
            jest.mocked(turnSuggestionsStateRetrieve).mockResolvedValueOnce({ muted: false, resolved_turns: [] })
            await expectLogic(logic, () => askAndOffer()).toDispatchActions(['setTurnSuggestionLedger'])
            let finishOlderRead: (state: { muted: boolean; resolved_turns: number[] }) => void = () => {}
            jest.mocked(turnSuggestionsStateRetrieve)
                .mockReturnValueOnce(new Promise((resolve) => (finishOlderRead = resolve)))
                .mockResolvedValueOnce({ muted: false, resolved_turns: [0] })

            await expectLogic(logic, () => {
                document.dispatchEvent(new Event('visibilitychange'))
                document.dispatchEvent(new Event('visibilitychange'))
            }).toDispatchActions(['setTurnSuggestionLedger'])
            finishOlderRead({ muted: false, resolved_turns: [] })
            await expectLogic(logic).toFinishAllListeners()

            expect(turnSuggestionsStateRetrieve).toHaveBeenCalledTimes(3)
            expect(logic.values.turnSuggestion).toBeNull()
        })

        it('keeps the offer hidden until the ledger loads, and retries a failed read', async () => {
            jest.useFakeTimers()
            try {
                jest.mocked(turnSuggestionsStateRetrieve).mockRejectedValueOnce(new Error('offline'))

                askAndOffer()
                await jest.advanceTimersByTimeAsync(0)
                expect(logic.values.turnSuggestion).toBeNull()

                await jest.advanceTimersByTimeAsync(1000)

                expect(turnSuggestionsStateRetrieve).toHaveBeenCalledTimes(2)
                expect(logic.values.turnSuggestion).toMatchObject({ kind: 'scout', turnIndex: 0 })
            } finally {
                jest.useRealTimers()
            }
        })
    })

    describe('_posthog/sdk_session handling', () => {
        it('stashes the adapter/session identity without rendering UI', async () => {
            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    notification('_posthog/sdk_session', {
                        taskRunId: 'run-1',
                        sessionId: 'sess_a1b2c3',
                        adapter: 'claude',
                    })
                )
            }).toFinishAllListeners()

            expect(logic.values.sdkSession).toEqual({ sessionId: 'sess_a1b2c3', adapter: 'claude' })
            expect(logic.values.threadItems).toEqual([])
        })
    })

    describe('reset clears notification state', () => {
        it('clears contextUsage, sdkSession and the Pi runtime on reset', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)
            await expectLogic(logic, () => {
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1', taskRuntime: 'pi' })
                logic.actions.ingestAcpFrame(notification('_posthog/usage_update', { used: { inputTokens: 1 } }))
                logic.actions.ingestAcpFrame(notification('_posthog/sdk_session', { adapter: 'codex' }))
            }).toFinishAllListeners()

            expect(logic.values.contextUsage).not.toBeNull()
            expect(logic.values.sdkSession).not.toBeNull()
            expect(logic.values.piRuntime).toBe(true)

            await expectLogic(logic, () => {
                logic.actions.reset()
            }).toFinishAllListeners()

            expect(logic.values.contextUsage).toBeNull()
            expect(logic.values.sdkSession).toBeNull()
            expect(logic.values.piRuntime).toBe(false)
        })
    })

    describe('mixed notification replay', () => {
        it('ingests known, unknown, and degenerate notifications without throwing, appending each once', async () => {
            const corpus: StoredLogEntry[] = [
                notification('_posthog/run_started', { runId: 'run-1' }),
                notification('_posthog/usage_update', { used: { inputTokens: 1 }, cost: null }),
                notification('_posthog/hologram_sync', { shards: 3 }),
                { type: 'notification', notification: { method: '_posthog/turn_complete' } },
                { type: 'notification', notification: { method: '_posthog/console', params: 'not-an-object' as any } },
                sessionUpdate({ sessionUpdate: 'plan_delta', entries: [] }),
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', text: 'hi' }),
            ]

            await expectLogic(logic, () => {
                corpus.forEach((entry) => logic.actions.ingestAcpFrame(entry))
            }).toFinishAllListeners()

            // The log is append-only — every frame lands once, in order.
            expect(logic.values.log.entries).toHaveLength(corpus.length)
        })
    })

    describe('telemetry parity', () => {
        it('emits TASK_RUN_STARTED once on the first run_started frame, always cold (wire carries no warmth)', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            logic.actions.openSseForRun({
                taskId: 'task-1',
                runId: 'run-1',
                traceId: 'trace-1',
            })

            await expectLogic(logic, () => {
                // A stray cold_start hint on the wire is ignored — pre-warming isn't wired yet.
                logic.actions.ingestAcpFrame(notification('_posthog/run_started', { cold_start: false }))
                logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
            }).toFinishAllListeners()

            const startedCalls = captureSpy.mock.calls.filter((c) => c[0] === 'task_run_started')
            expect(startedCalls.length).toEqual(1)
            expect(startedCalls[0][1]).toEqual(
                expect.objectContaining({
                    conversation_id: 'test-conversation',
                    trace_id: 'trace-1',
                    run_id: 'run-1',
                    task_id: 'task-1',
                    execution_type: 'sandbox',
                    cold_start: true,
                })
            )
        })

        it('emits TASK_RUN_TERMINATED with duration_ms measured from run start', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            logic.actions.openSseForRun({
                taskId: 'task-1',
                runId: 'run-1',
                traceId: 'trace-1',
            })

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
                logic.actions.handleTerminalStatus({ status: 'failed', errorMessage: 'boom' })
            }).toFinishAllListeners()

            const call = captureSpy.mock.calls.find((c) => c[0] === 'task_run_terminated')
            expect(call?.[1]).toEqual(
                expect.objectContaining({
                    conversation_id: 'test-conversation',
                    trace_id: 'trace-1',
                    run_id: 'run-1',
                    status: 'failed',
                    error_message: 'boom',
                    execution_type: 'sandbox',
                })
            )
            expect((call![1] as any).duration_ms).toBeGreaterThanOrEqual(0)
        })

        it('emits TOOL_CALL_COMPLETED once when a tool call reaches a terminal status', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            logic.actions.openSseForRun({
                taskId: 'task-1',
                runId: 'run-1',
                traceId: 'trace-1',
            })

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(
                    sessionUpdate({
                        sessionUpdate: 'tool_call',
                        toolCallId: 't1',
                        serverName: 'posthog',
                        toolName: 'exec',
                        rawInput: { command: 'call execute-sql {"query":"select 1"}' },
                        status: 'in_progress',
                    })
                )
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 't1', status: 'completed' })
                )
                // A second terminal update must not re-emit.
                logic.actions.ingestAcpFrame(
                    sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 't1', status: 'completed' })
                )
            }).toFinishAllListeners()

            const toolCalls = captureSpy.mock.calls.filter((c) => c[0] === 'tool_call_completed')
            expect(toolCalls.length).toEqual(1)
            expect(toolCalls[0][1]).toEqual(
                expect.objectContaining({
                    conversation_id: 'test-conversation',
                    trace_id: 'trace-1',
                    tool_call_id: 't1',
                    tool_qualified_name: 'execute-sql',
                    status: 'completed',
                    execution_type: 'sandbox',
                })
            )
        })

        it('commands the streamed run via the tasks relay on respondToPermission', async () => {
            logic.actions.openSseForRun({
                taskId: 'task-1',
                runId: 'run-1',
                traceId: 'trace-1',
            })
            logic.actions.ingestAcpFrame(
                notification('_posthog/permission_request', {
                    requestId: 'req-1',
                    toolCall: { toolCallId: 'tool-1', toolName: 'example_tool' },
                    options: [{ optionId: 'allow_once', name: 'Allow', kind: 'allow_once' }],
                }),
                'replay'
            )

            await expectLogic(logic, () => {
                logic.actions.respondToPermission({
                    requestId: 'req-1',
                    optionId: 'allow_once',
                })
            }).toFinishAllListeners()

            expect(tasksRunsCommandCreate).toHaveBeenCalledWith(
                '997',
                'task-1',
                'run-1',
                {
                    jsonrpc: '2.0',
                    method: 'permission_response',
                    params: { requestId: 'req-1', optionId: 'allow_once', customInput: undefined, answers: undefined },
                },
                { signal: expect.any(AbortSignal) }
            )
        })

        it.each([
            { label: 'a person allows', optionId: 'allow', automatic: false, confirmed: true },
            { label: 'a person declines', optionId: 'reject', automatic: false, confirmed: undefined },
            { label: 'an automatic allow', optionId: 'allow', automatic: true, confirmed: undefined },
        ])('confirms a saved approval only when $label', async ({ optionId, automatic, confirmed }) => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            const record = parsePermissionRequestFrame(
                {
                    type: 'permission_request',
                    requestId: 'req-saved',
                    toolCall: { toolCallId: 'tool-1', _meta: { persistsApproval: true } },
                    options: [
                        { optionId: 'allow', name: 'Yes, and approve this tool in PostHog', kind: 'allow_once' },
                        { optionId: 'reject', name: 'No', kind: 'reject_once' },
                    ],
                },
                'run-1'
            )!

            await expectLogic(logic, () => {
                logic.actions.deliverPermission(record, optionId, undefined, undefined, automatic)
            }).toFinishAllListeners()

            expect(jest.mocked(tasksRunsCommandCreate).mock.calls[0][3].params?.confirmPersistentApproval).toEqual(
                confirmed
            )
        })

        it('cancelRun cancels the streamed run via the tasks relay', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })

            await expectLogic(logic, () => {
                logic.actions.cancelRun()
            }).toFinishAllListeners()

            expect(tasksRunsCommandCreate).toHaveBeenCalledWith('997', 'task-1', 'run-1', {
                jsonrpc: '2.0',
                method: 'cancel',
            })
        })

        it('cancelRun cancels an explicit (warm) run the renderer is not streaming', async () => {
            // A warm Run is released by id without the renderer ever opening SSE against it.
            await expectLogic(logic, () => {
                logic.actions.cancelRun({ taskId: 'warm-task', runId: 'warm-run' })
            }).toFinishAllListeners()

            expect(tasksRunsCommandCreate).toHaveBeenCalledWith('997', 'warm-task', 'warm-run', {
                jsonrpc: '2.0',
                method: 'cancel',
            })
        })

        it('suppresses run lifecycle telemetry while replaying history on bootstrap', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                notification('_posthog/run_started', {}) as any,
                sessionUpdate({
                    sessionUpdate: 'tool_call',
                    toolCallId: 't1',
                    serverName: 'posthog',
                    toolName: 'exec',
                    rawInput: { command: 'call execute-sql {"query":"select 1"}' },
                    status: 'in_progress',
                }) as any,
                sessionUpdate({ sessionUpdate: 'tool_call_update', toolCallId: 't1', status: 'completed' }) as any,
            ])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            // History is folded in (run marked started, status terminal) but none of the lifecycle
            // events re-fire — the run lived and died in a prior session.
            expect(logic.values.runStarted).toEqual(true)
            expect(logic.values.currentRunStatus).toEqual('completed')
            const lifecycleEvents = ['task_run_started', 'task_run_terminated', 'tool_call_completed']
            expect(captureSpy.mock.calls.filter((c) => lifecycleEvents.includes(c[0] as string))).toEqual([])
        })
    })

    describe('crash affordance', () => {
        it('pushes a crash-variant error item and still captures task_run_terminated', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', traceId: 'trace-1' })

            await expectLogic(logic, () => {
                logic.actions.handleTerminalStatus({
                    status: 'failed',
                    errorMessage: 'Agent server crashed: boom',
                })
            }).toFinishAllListeners()

            const errorItem = logic.values.threadItems.find((item) => item.type === 'error')
            expect(errorItem?.variant).toEqual('crash')
            expect(errorItem?.errorMessage).toEqual('Agent server crashed: boom')
            // The existing termination telemetry is unchanged.
            const terminated = captureSpy.mock.calls.find((c) => c[0] === 'task_run_terminated')
            expect(terminated?.[1]).toEqual(
                expect.objectContaining({ status: 'failed', error_message: 'Agent server crashed: boom' })
            )
        })

        it('renders a plain failed run without the crash prefix as a raw error item', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })

            await expectLogic(logic, () => {
                logic.actions.handleTerminalStatus({ status: 'failed', errorMessage: 'usage limit reached' })
            }).toFinishAllListeners()

            const errorItem = logic.values.threadItems.find((item) => item.type === 'error')
            expect(errorItem?.variant).toEqual('error')
            expect(errorItem?.errorMessage).toEqual('usage limit reached')
        })

        it('does not push an error item for a failed run carrying no error message', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })

            await expectLogic(logic, () => {
                logic.actions.handleTerminalStatus({ status: 'failed' })
            }).toFinishAllListeners()

            expect(logic.values.threadItems.some((item) => item.type === 'error')).toEqual(false)
        })

        it('does not push an error item for a failed run replayed from history', async () => {
            await expectLogic(logic, () => {
                logic.actions.handleTerminalStatus({
                    status: 'failed',
                    errorMessage: 'Agent server crashed: old',
                    replayedFromHistory: true,
                })
            }).toFinishAllListeners()

            expect(logic.values.threadItems.some((item) => item.type === 'error')).toEqual(false)
        })
    })

    describe('stream-disconnect telemetry', () => {
        it('captures sandbox_stream_disconnected and surfaces the banner without spamming error items', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1', traceId: 'trace-1' })
            // Drive the per-drop counter to the cap so the next drop exhausts the budget.
            logic.actions.sseReconnecting(MAX_SSE_RECONNECT_ATTEMPTS)

            logic.actions.sseDropped()
            await flushPromises()

            expect(logic.values.sseStatus).toEqual('error')
            const disconnect = captureSpy.mock.calls.find((c) => c[0] === 'sandbox_stream_disconnected')
            expect(disconnect?.[1]).toEqual(
                expect.objectContaining({
                    conversation_id: 'test-conversation',
                    trace_id: 'trace-1',
                    run_id: 'run-1',
                    task_id: 'task-1',
                    error_title: 'Cloud stream failed',
                    retryable: true,
                    reconnect_attempts: MAX_SSE_RECONNECT_ATTEMPTS,
                    cumulative_reconnect_attempts: 1,
                    was_bootstrapping: false,
                    execution_type: 'sandbox',
                })
            )
            // The failure surfaces via the single footer banner, NOT an appended inline error item (the
            // old behavior stacked a fresh red bubble on every drop — the spam this change removes).
            expect(logic.values.runConnectionState?.kind).toEqual('connection_failed')
            expect(logic.values.threadItems.some((item) => item.type === 'error')).toEqual(false)
        })

        it('projects the reconnect attempt counter into runConnectionState for the footer banner', () => {
            logic.actions.sseReconnecting(3)
            expect(logic.values.runConnectionState).toEqual({
                kind: 'reconnecting',
                retryable: false,
                attempt: 3,
                maxAttempts: MAX_SSE_RECONNECT_ATTEMPTS,
            })
        })

        it('retries the snapshot before teardown and reports was_bootstrapping=true on exhaustion', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)
            const getLogEntriesSpy = jest.spyOn(api.tasks.runs, 'getLogEntries').mockRejectedValue({ status: 500 })

            jest.useFakeTimers()
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            // The snapshot is retried before the live stream is torn down; advance past the backoff.
            await jest.advanceTimersByTimeAsync(10_000)
            await flushPromises()

            // A transient history blip must not tear down on the first failure — only exhausting the retries does.
            expect(getLogEntriesSpy).toHaveBeenCalledTimes(MAX_HISTORY_FETCH_ATTEMPTS)
            // The history fetch failed during bootstrap and no `_posthog/run_started` ever arrived, so
            // the provisioning flag is still set even though the SSE briefly opened (connect-first).
            const disconnect = captureSpy.mock.calls.find((c) => c[0] === 'sandbox_stream_disconnected')
            expect(disconnect?.[1]).toEqual(expect.objectContaining({ was_bootstrapping: true }))
            // A live run with no history cannot render a thread, so the footer reports the connection as lost.
            expect(logic.values.runConnectionState?.kind).toEqual('connection_failed')

            jest.useRealTimers()
        })
    })

    describe('stream phase', () => {
        it('is provisioning while the stream is open before run_started, then flips to thinking', async () => {
            expect(logic.values.streamPhase).toEqual('idle')

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            await MockStream.latest().emitOpen()

            // SSE open, agent not started yet — provisioning, surfacing _posthog/progress.
            logic.actions.ingestAcpFrame(notification('_posthog/progress', { label: 'Setting up sandbox' }))
            expect(logic.values.streamPhase).toEqual('provisioning')
            expect(logic.values.currentProgress).toEqual('Setting up sandbox')

            // run_started arrives — phase flips to thinking.
            logic.actions.ingestAcpFrame(notification('_posthog/run_started', {}))
            expect(logic.values.streamPhase).toEqual('thinking')

            // turn_complete ends the turn — back to idle.
            logic.actions.ingestAcpFrame(notification('_posthog/turn_complete', {}))
            expect(logic.values.streamPhase).toEqual('idle')
        })

        it('tracks the optional task_run_state stage off the wire', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()
            await source.emitOpen()

            await source.emitMessage({ type: 'task_run_state', status: 'in_progress', stage: 'build' })

            expect(logic.values.currentStage).toEqual('build')
        })
    })

    describe('reconnect refinements', () => {
        it('forgives a healthy connection drop — no reconnectAttempt increment but still schedules a reopen', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()

            jest.useFakeTimers()
            // sseOpened stamps cache.sseConnectedAtMs in fake-time; drain the open then advance past
            // the healthy threshold before dropping.
            await source.emitOpen()
            const beforeDrop = MockStream.connections.length
            jest.advanceTimersByTime(SSE_HEALTHY_CONNECTION_MS + 1_000)

            logic.actions.sseDropped()
            await flushPromises()

            // Healthy drop: per-drop budget untouched, but cumulative still grows and a reopen is scheduled.
            expect(logic.values.reconnectAttempt).toEqual(0)
            expect(logic.values.cumulativeReconnectAttempt).toEqual(1)
            expect(logic.values.sseStatus).toEqual('reconnecting')

            await jest.advanceTimersByTimeAsync(SSE_RECONNECT_BASE_DELAY_MS)
            expect(MockStream.connections.length).toEqual(beforeDrop + 1)
            jest.useRealTimers()
        })

        it('fails on the cumulative cap even when the per-drop counter keeps resetting', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            await MockStream.latest().emitOpen()
            // Drive the cumulative counter to the cap without growing the per-drop counter, as a
            // clean-EOF reopen loop would (every reopen resets reconnectAttempt to 0).
            for (let i = 0; i < MAX_CUMULATIVE_RECONNECT_ATTEMPTS; i++) {
                logic.actions.sseReconnecting(0)
            }
            expect(logic.values.cumulativeReconnectAttempt).toEqual(MAX_CUMULATIVE_RECONNECT_ATTEMPTS)

            logic.actions.sseDropped()
            await flushPromises()

            // The (cumulative + 1)th reconnect crosses the bound → terminal error.
            expect(logic.values.sseStatus).toEqual('error')
        })
    })

    describe('permission_request ingest', () => {
        // An external MCP request prompts, so the lifecycle tests below can exercise the card.
        const permissionFrame: PermissionRequestFrame = {
            type: 'permission_request',
            requestId: 'req-1',
            toolCall: {
                toolCallId: 't1',
                serverName: 'other',
                toolName: 'write',
                _meta: { claudeCode: { toolName: 'mcp__other__write' } },
                rawInput: { value: 'new' },
                title: 'Write data',
                status: 'pending',
            },
            options: [
                { optionId: 'allow_once', name: 'Approve', kind: 'allow_once' },
                { optionId: 'reject', name: 'Decline', kind: 'reject' },
            ],
        }

        describe.each([false, true])('approval delivery (automatic=%s)', (automatic) => {
            const readinessError = { status: 503, code: 'agent_session_not_ready' }
            const accepted = { jsonrpc: '2.0', result: { resolved: true } }
            const answers = { 'Which environment?': 'Example environment' }
            const submit = (): void => {
                const record = parsePermissionRequestFrame(permissionFrame, 'run-1')!
                if (automatic) {
                    logic.actions.autoApprovePermissionRequest(record, 'allow_once')
                } else {
                    logic.actions.ingestPermissionRequest(record)
                    logic.actions.respondToPermission({ requestId: record.requestId, optionId: 'allow_once', answers })
                }
            }

            beforeEach(() => {
                jest.useFakeTimers()
                jest.spyOn(posthog, 'captureException').mockImplementation(() => undefined as never)
                jest.spyOn(lemonToast, 'error').mockImplementation(() => undefined as never)
                logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            })

            afterEach(() => jest.useRealTimers())

            test('retries readiness rejections with one stable approval until confirmed', async () => {
                const command = jest.mocked(tasksRunsCommandCreate)
                let accept!: (value: typeof accepted) => void
                command
                    .mockRejectedValueOnce(readinessError)
                    .mockRejectedValueOnce(readinessError)
                    .mockRejectedValueOnce(readinessError)
                    .mockImplementationOnce(
                        () =>
                            new Promise((resolve) => {
                                accept = resolve
                            })
                    )
                submit()
                await jest.advanceTimersByTimeAsync(0)
                expect(command).toHaveBeenCalledTimes(1)
                expect(logic.values.respondingToPermission).toBe(true)
                if (!automatic) {
                    expect(logic.values.pendingPermissionRequest?.requestId).toBe('req-1')
                    logic.actions.respondToPermission({ requestId: 'req-1', optionId: 'reject' })
                    expect(command).toHaveBeenCalledTimes(1)
                }
                await jest.advanceTimersByTimeAsync(250)
                expect(command).toHaveBeenCalledTimes(2)
                await jest.advanceTimersByTimeAsync(500)
                expect(command).toHaveBeenCalledTimes(3)
                await jest.advanceTimersByTimeAsync(1000)
                expect(command).toHaveBeenCalledTimes(4)
                expect(logic.values.resolvedPermissionRequestIds.has('req-1')).toBe(false)
                accept(accepted)
                await jest.advanceTimersByTimeAsync(0)
                expect(logic.values.pendingPermissionRequest).toBeNull()
                expect(logic.values.respondingToPermission).toBe(false)
                expect(logic.values.resolvedPermissionRequestIds.has('req-1')).toBe(true)
                const first = command.mock.calls[0].slice(0, 4)
                expect(first.slice(0, 3)).toEqual(['997', 'task-1', 'run-1'])
                for (const call of command.mock.calls) {
                    expect(call.slice(0, 4)).toEqual(first)
                }
            })

            test.each(['exhausted', 'rpc_error', 'transport', 'request_timeout'])(
                'preserves a manual card after %s and accepts a later manual retry',
                async (outcome) => {
                    const command = jest.mocked(tasksRunsCommandCreate)
                    if (outcome === 'exhausted') {
                        command.mockRejectedValue(readinessError)
                    } else if (outcome === 'rpc_error') {
                        command.mockResolvedValue({
                            jsonrpc: '2.0',
                            error: { code: -32000, message: 'No pending permission request found for id: req-1' },
                        })
                    } else if (outcome === 'transport') {
                        command.mockRejectedValue(new TypeError('Network request failed'))
                    } else {
                        command.mockImplementation(() => new Promise(() => {}))
                    }
                    submit()
                    await jest.advanceTimersByTimeAsync(10_000)
                    expect(command).toHaveBeenCalledTimes(outcome === 'exhausted' ? 12 : 1)
                    expect(logic.values.pendingPermissionRequest?.requestId).toBe('req-1')
                    expect(logic.values.respondingToPermission).toBe(false)
                    expect(logic.values.resolvedPermissionRequestIds.has('req-1')).toBe(false)
                    const failedAttempts = command.mock.calls.length
                    await jest.advanceTimersByTimeAsync(10_000)
                    expect(command).toHaveBeenCalledTimes(failedAttempts)
                    command.mockResolvedValue(accepted)
                    logic.actions.respondToPermission({ requestId: 'req-1', optionId: 'allow_once', answers })
                    await jest.advanceTimersByTimeAsync(0)
                    expect(command.mock.lastCall?.[3].params).toEqual({
                        requestId: 'req-1',
                        optionId: 'allow_once',
                        customInput: undefined,
                        answers,
                    })
                    expect(logic.values.pendingPermissionRequest).toBeNull()
                }
            )

            test.each(['replacement', 'terminal', 'resolved', 'unmount', 'reset'])(
                'cancels an outstanding request on %s and ignores its completion',
                async (change) => {
                    const command = jest.mocked(tasksRunsCommandCreate)
                    let complete!: (value: typeof accepted) => void
                    command.mockImplementation(
                        () =>
                            new Promise((resolve) => {
                                complete = resolve
                            })
                    )
                    submit()
                    await jest.advanceTimersByTimeAsync(0)
                    const signal = command.mock.calls[0][4]?.signal
                    if (change === 'replacement') {
                        logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-2' })
                    } else if (change === 'terminal') {
                        logic.actions.handleTerminalStatus({ status: 'completed' })
                    } else if (change === 'resolved') {
                        logic.actions.ingestAcpFrame(
                            notification('_posthog/permission_resolved', { requestId: 'req-1' })
                        )
                    } else if (change === 'reset') {
                        logic.actions.reset()
                    } else {
                        logic.unmount()
                        logic.mount()
                    }
                    expect(signal?.aborted).toBe(true)
                    complete(accepted)
                    await jest.advanceTimersByTimeAsync(20_000)
                    expect(command).toHaveBeenCalledTimes(1)
                    expect(logic.values.pendingPermissionRequest).toBeNull()
                    expect(logic.values.respondingToPermission).toBe(false)
                    expect(logic.values.resolvedPermissionRequestIds.has('req-1')).toBe(change === 'resolved')
                }
            )

            test('drops the card when the target run has already ended', async () => {
                const command = jest
                    .mocked(tasksRunsCommandCreate)
                    .mockRejectedValue({ status: 409, code: 'permission_target_ended' })
                submit()
                await jest.advanceTimersByTimeAsync(10_000)
                expect(command).toHaveBeenCalledTimes(1)
                expect(logic.values.pendingPermissionRequest).toBeNull()
                expect(logic.values.respondingToPermission).toBe(false)
            })

            test('cancels an outstanding request when the streamed run is canceled', async () => {
                const command = jest.mocked(tasksRunsCommandCreate)
                let complete!: (value: typeof accepted) => void
                command
                    .mockImplementationOnce(
                        () =>
                            new Promise((resolve) => {
                                complete = resolve
                            })
                    )
                    .mockResolvedValue(accepted)
                submit()
                await jest.advanceTimersByTimeAsync(0)
                const signal = command.mock.calls[0][4]?.signal
                logic.actions.cancelRun()
                expect(signal?.aborted).toBe(true)
                complete(accepted)
                await jest.advanceTimersByTimeAsync(20_000)
                expect(command.mock.calls.filter((call) => call[3].method === 'permission_response')).toHaveLength(1)
                expect(logic.values.respondingToPermission).toBe(false)
                expect(logic.values.resolvedPermissionRequestIds.has('req-1')).toBe(false)
            })

            test('keeps the delivery alive when a warm run outside this stream is canceled', async () => {
                const command = jest.mocked(tasksRunsCommandCreate).mockRejectedValue(readinessError)
                submit()
                await jest.advanceTimersByTimeAsync(250)
                logic.actions.cancelRun({ taskId: 'warm-task', runId: 'warm-run' })
                await jest.advanceTimersByTimeAsync(500)
                expect(command.mock.calls.filter((call) => call[3].method === 'permission_response')).toHaveLength(3)
            })

            test('stops readiness retries when another client resolves this permission', async () => {
                const command = jest.mocked(tasksRunsCommandCreate).mockRejectedValue(readinessError)
                submit()
                await jest.advanceTimersByTimeAsync(250)
                logic.actions.ingestAcpFrame(
                    notification('_posthog/permission_resolved', { requestId: 'different-request' })
                )
                await jest.advanceTimersByTimeAsync(500)
                expect(command).toHaveBeenCalledTimes(3)
                logic.actions.ingestAcpFrame(notification('_posthog/permission_resolved', { requestId: 'req-1' }))
                await jest.advanceTimersByTimeAsync(10_000)
                expect(command).toHaveBeenCalledTimes(3)
                expect(logic.values.pendingPermissionRequest).toBeNull()
            })
        })

        it('parses a permission_request frame into a PermissionRequestRecord', () => {
            const record = parsePermissionRequestFrame(permissionFrame)
            expect(record).not.toBeNull()
            expect(record?.requestId).toEqual('req-1')
            expect(record?.toolCallId).toEqual('t1')
            expect(record?.toolName).toEqual('mcp__other__write')
            expect(record?.options.map((o) => o.kind)).toEqual(['allow_once', 'reject'])
            expect(record?.rawToolCall.rawServerName).toEqual('other')
            expect(record?.rawToolCall.rawToolName).toEqual('write')
            expect(record?.rawToolCall.input).toEqual({ value: 'new' })
            expect(record?.rawToolCall.meta).toEqual({ claudeCode: { toolName: 'mcp__other__write' } })
        })

        it.each([
            ['posthog', 'call query-trends {}', 'auto_allow'],
            ['posthog', 'call posthog-connection-call {"connection_id":"1","tool":"execute-sql"}', 'prompt'],
            ['posthog', 'call posthog-connection-forward {"connection_id":"1","method":"GET"}', 'prompt'],
            ['other', 'call query-trends {}', 'prompt'],
        ])('preserves permission policy for a native %s exec: %s', (server, command, decision) => {
            const record = parsePermissionRequestFrame({
                type: 'permission_request',
                requestId: 'native-request',
                toolCall: {
                    toolCallId: 'native-tool',
                    rawInput: { command },
                    _meta: { posthog: { toolName: `mcp__${server}__exec`, mcp: { server, tool: 'exec' } } },
                },
                options: [{ optionId: 'allow', name: 'Allow', kind: 'allow_once' }],
            })!
            expect(record.toolName).toEqual(`mcp__${server}__exec`)
            expect(defaultPermissionDecision(record)).toEqual(decision)
        })

        it('returns null for a frame with no usable options', () => {
            expect(parsePermissionRequestFrame({ ...permissionFrame, options: [] })).toBeNull()
            expect(parsePermissionRequestFrame({ type: 'permission_request', requestId: 'r', toolCall: {} })).toBeNull()
        })

        it('keeps a reject_once option and parses _meta.customInput (the previously-dropped decline)', () => {
            // Exact shape the agent adapter emits (see ee/hogai/sandbox/log.jsonl): the decline option
            // is `reject_once` carrying `_meta.customInput`, which the old exact-match allowlist dropped.
            const frame = {
                type: 'permission_request',
                requestId: 'req-2',
                toolCall: { toolCallId: 't2', title: 'exec' },
                options: [
                    { optionId: 'allow', name: 'Yes', kind: 'allow_once' },
                    { optionId: 'allow_always', name: 'Yes, always allow', kind: 'allow_always' },
                    {
                        optionId: 'reject',
                        name: 'No, and tell the agent what to do differently',
                        kind: 'reject_once',
                        _meta: { customInput: true },
                    },
                ],
            }
            const record = parsePermissionRequestFrame(frame as unknown as PermissionRequestFrame)
            expect(record?.options.map((o) => o.kind)).toEqual(['allow_once', 'allow_always', 'reject_once'])
            expect(record?.options.find((o) => o.kind === 'reject_once')?.customInput).toEqual(true)
        })

        it('keeps Claude tool metadata on the raw tool call', () => {
            const record = parsePermissionRequestFrame({
                type: 'permission_request',
                requestId: 'req-2',
                toolCall: {
                    toolCallId: 't9',
                    title: 'Edit `app.ts`',
                    status: 'pending',
                    _meta: { claudeCode: { toolName: 'Edit' } },
                },
                options: [{ optionId: 'allow_once', name: 'Approve', kind: 'allow_once' }],
            })
            expect(record).not.toBeNull()
            expect(record?.toolName).toEqual('Edit')
            expect(record?.rawToolCall.rawToolName).toEqual('')
            expect(record?.rawToolCall.meta).toEqual({ claudeCode: { toolName: 'Edit' } })
        })

        it('populates pendingPermissionRequest off a permission_request SSE frame', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)

            await MockStream.latest().emitMessage({ ...permissionFrame })

            expect(logic.values.pendingPermissionRequest?.requestId).toEqual('req-1')
            expect(logic.values.pendingPermissionRequest?.toolCallId).toEqual('t1')
            expect(captureSpy).toHaveBeenCalledWith(
                'permission_requested',
                expect.objectContaining({ request_id: 'req-1', execution_type: 'sandbox' })
            )
        })

        it('auto-approves a PostHog MCP operation without showing a card', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            // Resolving the proxy stream target mints a token before `openStream`, so the connection
            // registers a microtask later — flush before grabbing it.
            await flushPromises()
            const source = MockStream.latest()

            await source.emitMessage({
                ...permissionFrame,
                requestId: 'req-auto',
                toolCall: {
                    ...permissionFrame.toolCall,
                    serverName: 'posthog',
                    toolName: 'exec',
                    _meta: { claudeCode: { toolName: 'mcp__posthog__exec' } },
                    rawInput: { command: 'call insight-update {"id":"abc"}' },
                },
            })

            expect(logic.values.pendingPermissionRequest).toBeNull()
            expect(tasksRunsCommandCreate).toHaveBeenCalledWith(
                '997',
                'task-1',
                'run-1',
                {
                    jsonrpc: '2.0',
                    method: 'permission_response',
                    params: { requestId: 'req-auto', optionId: 'allow_once' },
                },
                { signal: expect.any(AbortSignal) }
            )
            expect(captureSpy).toHaveBeenCalledWith(
                'permission_auto_approved',
                expect.objectContaining({ request_id: 'req-auto', execution_type: 'sandbox' })
            )
        })

        it('auto-approves a built-in tool without showing a card', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()

            await source.emitMessage({
                type: 'permission_request',
                requestId: 'req-bash',
                toolCall: {
                    toolCallId: 't-bash',
                    _meta: { claudeCode: { toolName: 'Bash' } },
                    title: 'Bash',
                    rawInput: { command: 'ls -la' },
                },
                options: [{ optionId: 'allow', name: 'Yes', kind: 'allow_once' }],
            })

            expect(logic.values.pendingPermissionRequest).toBeNull()
            expect(tasksRunsCommandCreate).toHaveBeenCalledWith(
                '997',
                'task-1',
                'run-1',
                {
                    jsonrpc: '2.0',
                    method: 'permission_response',
                    params: { requestId: 'req-bash', optionId: 'allow' },
                },
                { signal: expect.any(AbortSignal) }
            )
        })

        describe('full-auto mode', () => {
            // A `bypassPermissions` run opts out of tool approvals. The mode arrives only on the
            // session/new meta, so this also guards that seed parsing.
            it('auto-approves an external MCP tool once session/new seeds bypassPermissions', async () => {
                logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
                await flushPromises()
                const source = MockStream.latest()

                await source.emitMessage(
                    notification('session/new', { _meta: { permissionMode: 'bypassPermissions' } })
                )
                await source.emitMessage({
                    ...permissionFrame,
                    requestId: 'req-destructive-fa',
                    toolCall: {
                        ...permissionFrame.toolCall,
                        rawInput: { value: 'changed' },
                    },
                })
                await new Promise((resolve) => setTimeout(resolve, 0))

                expect(logic.values.pendingPermissionRequest).toBeNull()
                expect(tasksRunsCommandCreate).toHaveBeenCalledWith(
                    '997',
                    'task-1',
                    'run-1',
                    {
                        jsonrpc: '2.0',
                        method: 'permission_response',
                        params: { requestId: 'req-destructive-fa', optionId: 'allow_once' },
                    },
                    { signal: expect.any(AbortSignal) }
                )
            })

            it.each([
                {
                    label: 'a connected-project operation',
                    toolCall: {
                        serverName: 'posthog',
                        toolName: 'exec',
                        _meta: { claudeCode: { toolName: 'mcp__posthog__exec' } },
                        rawInput: {
                            command: 'call posthog-connection-call {"connection_id":"1","tool":"feature-flag-delete"}',
                        },
                    },
                },
                {
                    label: 'a question instead of picking an answer',
                    toolCall: {
                        _meta: {
                            codeToolKind: 'question',
                            questions: [{ question: 'Which goal?', options: [{ label: 'A' }, { label: 'B' }] }],
                        },
                        rawInput: {},
                    },
                },
                {
                    label: 'an approval saved beyond the run',
                    toolCall: { _meta: { claudeCode: { toolName: 'mcp__other__write' }, persistsApproval: true } },
                },
            ])('still surfaces $label', async ({ toolCall }) => {
                logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
                await flushPromises()
                const source = MockStream.latest()

                await source.emitMessage(
                    notification('session/new', { _meta: { permissionMode: 'bypassPermissions' } })
                )
                await source.emitMessage({
                    ...permissionFrame,
                    requestId: 'req-surfaced',
                    toolCall: { ...permissionFrame.toolCall, ...toolCall },
                })

                expect(logic.values.pendingPermissionRequest?.requestId).toEqual('req-surfaced')
                expect(tasksRunsCommandCreate).not.toHaveBeenCalled()
            })
        })

        it('falls back to a manual card when the auto-approve POST fails', async () => {
            ;(tasksRunsCommandCreate as jest.Mock).mockRejectedValue({ status: 502 })
            jest.spyOn(posthog, 'captureException').mockImplementation(() => undefined as any)
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()

            await source.emitMessage({
                ...permissionFrame,
                requestId: 'req-fail',
                toolCall: {
                    ...permissionFrame.toolCall,
                    serverName: 'posthog',
                    toolName: 'exec',
                    _meta: { claudeCode: { toolName: 'mcp__posthog__exec' } },
                    rawInput: { command: 'call insight-create {"name":"x"}' },
                },
            })

            expect(logic.values.pendingPermissionRequest?.requestId).toEqual('req-fail')
        })

        it('drives a generic task viewer with no conversation id', async () => {
            expect.assertions(4)
            // The renderer must work for runs created by other products that never mint a Conversation:
            // keyed by task id, commanding the relay by (task, run), with conversation_id absent from telemetry.
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            const viewerLogic = runStreamLogic({ streamKey: 'task-7' })
            viewerLogic.mount()
            try {
                viewerLogic.actions.openSseForRun({ taskId: 'task-7', runId: 'run-7' })
                viewerLogic.actions.ingestPermissionRequest(parsePermissionRequestFrame(permissionFrame, 'run-7')!)
                await expectLogic(viewerLogic, () => {
                    viewerLogic.actions.respondToPermission({ requestId: 'req-1', optionId: 'allow_once' })
                }).toFinishAllListeners()

                expect(tasksRunsCommandCreate).toHaveBeenCalledWith(
                    '997',
                    'task-7',
                    'run-7',
                    {
                        jsonrpc: '2.0',
                        method: 'permission_response',
                        params: {
                            requestId: 'req-1',
                            optionId: 'allow_once',
                            customInput: undefined,
                            answers: undefined,
                        },
                    },
                    { signal: expect.any(AbortSignal) }
                )
                const permRequested = captureSpy.mock.calls.find((c) => c[0] === 'permission_requested')
                expect(permRequested).not.toBeUndefined()
                if (!permRequested) {
                    throw new Error('permission_requested telemetry was not captured')
                }
                const telemetryPayload = permRequested[1] as any
                expect(telemetryPayload.conversation_id).toBeUndefined()
                expect(telemetryPayload.task_id).toEqual('task-7')
            } finally {
                viewerLogic.unmount()
            }
        })

        it('clears the pending request and commands the run on respondToPermission', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            logic.actions.ingestPermissionRequest(parsePermissionRequestFrame(permissionFrame, 'run-1')!)

            await expectLogic(logic, () => {
                logic.actions.respondToPermission({
                    requestId: 'req-1',
                    optionId: 'allow_once',
                })
            }).toFinishAllListeners()

            expect(logic.values.pendingPermissionRequest).toBeNull()
            expect(logic.values.respondingToPermission).toEqual(false)
            expect(tasksRunsCommandCreate).toHaveBeenCalledWith(
                '997',
                'task-1',
                'run-1',
                {
                    jsonrpc: '2.0',
                    method: 'permission_response',
                    params: { requestId: 'req-1', optionId: 'allow_once', customInput: undefined, answers: undefined },
                },
                { signal: expect.any(AbortSignal) }
            )
        })

        it('keeps the card pending and surfaces an error when the reply command fails', async () => {
            ;(tasksRunsCommandCreate as jest.Mock).mockRejectedValue({ status: 502 })
            const exceptionSpy = jest.spyOn(posthog, 'captureException').mockImplementation(() => undefined as any)
            const toastSpy = jest.spyOn(lemonToast, 'error').mockImplementation(() => undefined as any)
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            logic.actions.ingestPermissionRequest(parsePermissionRequestFrame(permissionFrame, 'run-1')!)

            await expectLogic(logic, () => {
                logic.actions.respondToPermission({
                    requestId: 'req-1',
                    optionId: 'allow_once',
                })
            }).toFinishAllListeners()

            expect(logic.values.pendingPermissionRequest?.requestId).toEqual('req-1')
            // A failed reply POST must not tear down the live stream — the run is still alive and
            // blocked on this approval; only the card's buttons re-enable for a retry.
            expect(logic.values.sseStatus).not.toEqual('error')
            expect(logic.values.respondingToPermission).toEqual(false)
            expect(exceptionSpy).toHaveBeenCalled()
            expect(toastSpy).toHaveBeenCalled()
        })

        it('ignores a replayed permission_request envelope once the request is resolved', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()

            await source.emitMessage({ ...permissionFrame })
            await expectLogic(logic, () => {
                logic.actions.respondToPermission({
                    requestId: 'req-1',
                    optionId: 'allow_once',
                })
            }).toFinishAllListeners()
            expect(logic.values.pendingPermissionRequest).toBeNull()

            // A reconnect's resume re-delivers the envelope verbatim.
            await source.emitMessage({ ...permissionFrame })

            expect(logic.values.pendingPermissionRequest).toBeNull()
            expect(captureSpy).toHaveBeenCalledTimes(1)
        })

        it('does not double-capture telemetry when the same envelope arrives twice while pending', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()

            await source.emitMessage({ ...permissionFrame })
            await source.emitMessage({ ...permissionFrame })

            expect(logic.values.pendingPermissionRequest?.requestId).toEqual('req-1')
            expect(captureSpy).toHaveBeenCalledTimes(1)
        })

        test.each([
            ['_posthog/sdk_session', 'run-1', true, true],
            ['_posthog/run_started', 'run-1', true, true],
            ['_posthog/sdk_session', 'ancestor-run', true, false],
            ['_posthog/run_started', 'ancestor-run', true, false],
            [undefined, undefined, true, false],
            [undefined, undefined, false, true],
        ] as const)(
            'restores approvals using run markers (%s, %s, resumed=%s)',
            async (method, sourceRunId, resumed, actionable) => {
                const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
                jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                    ...(method
                        ? [
                              notification(method, {
                                  [method === '_posthog/sdk_session' ? 'taskRunId' : 'runId']: sourceRunId,
                              }),
                          ]
                        : []),
                    notification('_posthog/permission_request', {
                        requestId: 'req-1',
                        toolCall: permissionFrame.toolCall,
                        options: permissionFrame.options,
                    }),
                ])
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({
                    status: 'in_progress',
                    state: resumed ? { resume_from_run_id: 'ancestor-run' } : {},
                } as any)

                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                await flushPromises()

                expect(logic.values.pendingPermissionRequest?.requestId).toEqual(actionable ? 'req-1' : undefined)
                expect(captureSpy).not.toHaveBeenCalledWith('permission_requested', expect.anything())
                logic.actions.respondToPermission({ requestId: 'req-1', optionId: 'allow_once' })
                await flushPromises()
                expect(tasksRunsCommandCreate).toHaveBeenCalledTimes(actionable ? 1 : 0)
            }
        )

        it('drops a logged permission_request that has a matching permission_resolved entry', async () => {
            jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue([
                notification('_posthog/permission_request', {
                    requestId: 'req-1',
                    toolCall: permissionFrame.toolCall,
                    options: permissionFrame.options,
                }) as any,
                notification('_posthog/permission_resolved', { requestId: 'req-1', optionId: 'allow_once' }) as any,
            ])
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            expect(logic.values.pendingPermissionRequest).toBeNull()
        })

        it('clears the pending card when another client resolves the request', async () => {
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            logic.actions.ingestPermissionRequest(parsePermissionRequestFrame(permissionFrame, 'run-1')!)
            expect(logic.values.pendingPermissionRequest?.requestId).toEqual('req-1')

            await expectLogic(logic, () => {
                logic.actions.ingestAcpFrame(notification('_posthog/permission_resolved', { requestId: 'req-1' }))
            }).toFinishAllListeners()

            expect(logic.values.pendingPermissionRequest).toBeNull()
        })

        it('drops the pending card when the run reaches a terminal status, but not before', () => {
            logic.actions.ingestPermissionRequest(parsePermissionRequestFrame(permissionFrame, 'run-1')!)

            logic.actions.handleTerminalStatus({ status: 'queued' })
            expect(logic.values.pendingPermissionRequest?.requestId).toEqual('req-1')

            logic.actions.handleTerminalStatus({ status: 'completed' })
            expect(logic.values.pendingPermissionRequest).toBeNull()
        })
    })

    describe('agent-proxy stream routing', () => {
        beforeEach(() => {
            ;(tasksRunsStreamTokenRetrieve as jest.Mock).mockReset()
        })

        it.each([
            { name: 'token before history', historyFirst: false, proxy: true, remint: false },
            { name: 'history before token', historyFirst: true, proxy: true, remint: false },
            { name: 'Django fallback after history', historyFirst: true, proxy: false, remint: false },
            { name: 'token retry after history', historyFirst: true, proxy: true, remint: true },
        ])('replays a refreshed run without a stored cursor with $name', async ({ historyFirst, proxy, remint }) => {
            window.sessionStorage.setItem('posthog-ai:stream-resume:run-1', '1700-0')
            const target = { token: 'test-token', stream_base_url: proxy ? 'https://proxy.example' : null }
            let resolveToken!: (value: typeof target) => void
            let resolveLogs!: (value: StoredLogEntry[]) => void
            ;(tasksRunsStreamTokenRetrieve as jest.Mock)
                .mockImplementationOnce(() => new Promise((resolve) => (resolveToken = resolve)))
                .mockResolvedValue(target)
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)
            const logsSpy = jest
                .spyOn(api.tasks.runs, 'getLogEntries')
                .mockReturnValue(new Promise((resolve) => (resolveLogs = resolve)))
            if (remint) {
                ;(api.tasks.runs.openStream as jest.Mock).mockRejectedValueOnce({ status: 401 })
            }
            const history = [
                {
                    ...sessionUpdate({
                        sessionUpdate: 'agent_message',
                        content: { type: 'text', text: 'Checking the layout.' },
                    }),
                    event_id: 'boot-2',
                    first_event_id: 'boot-1',
                },
            ]

            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            expect(logsSpy).toHaveBeenCalledTimes(1)
            if (historyFirst) {
                resolveLogs(history)
            } else {
                resolveToken(target)
            }
            await flushPromises()
            if (historyFirst) {
                resolveToken(target)
            } else {
                resolveLogs(history)
            }
            await flushPromises()

            for (const [, , options] of (api.tasks.runs.openStream as jest.Mock).mock.calls) {
                expect(options.lastEventId).toBeUndefined()
                expect(options.startLatest).toBe(false)
            }
            expect(MockStream.connections).toHaveLength(1)
            expect(logsSpy).toHaveBeenCalledTimes(1)
            expect(
                logic.values.threadItems.filter((item) => item.type === 'assistant_message').map((item) => item.text)
            ).toEqual(['Checking the layout.'])

            await MockStream.latest().emitMessage(
                sessionUpdate({ sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: 'Next step.' } }),
                '1700-3'
            )
            jest.useFakeTimers()
            try {
                await MockStream.latest().emitClose()
                await jest.advanceTimersByTimeAsync(2000)
                await flushPromises()
                expect(MockStream.connections).toHaveLength(2)
                expect(MockStream.latest().options.lastEventId).toEqual('1700-3')
                expect(
                    logic.values.threadItems
                        .filter((item) => item.type === 'assistant_message')
                        .map((item) => item.text)
                ).toEqual(['Checking the layout.', 'Next step.'])
            } finally {
                jest.useRealTimers()
            }
        })

        it.each(['failed request', 'empty stream', 'fresh stream'])(
            'recovers responses across a cursorless startup reconnect after a %s',
            async (drop) => {
                const target = { token: 'test-token', stream_base_url: 'https://proxy.example' }
                let resolveToken!: (value: typeof target) => void
                const nextToken = new Promise((resolve) => (resolveToken = resolve))
                ;(tasksRunsStreamTokenRetrieve as jest.Mock)
                    .mockResolvedValueOnce(target)
                    .mockReturnValueOnce(nextToken)
                    .mockResolvedValue(target)
                if (drop !== 'fresh stream') {
                    window.sessionStorage.setItem('posthog-ai:stream-resume:run-1', '1700-0')
                }
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)
                const savedReply = (text: string, eventId: string): StoredLogEntry => ({
                    ...sessionUpdate({ sessionUpdate: 'agent_message', content: { type: 'text', text } }),
                    event_id: eventId,
                })
                const originalHistory = [savedReply('Saved reply.', 'boot-1')]
                const recoveredHistory = [
                    ...originalHistory,
                    notification('_posthog/user_message', { content: 'Persisted follow-up.' }),
                    savedReply('Reply during disconnect.', 'boot-2'),
                    savedReply('Reply during recovery.', 'boot-3'),
                ]
                let recovering = false
                let resolveHistory!: (entries: StoredLogEntry[]) => void
                const nextHistory = new Promise<StoredLogEntry[]>((resolve) => (resolveHistory = resolve))
                const logsSpy = jest
                    .spyOn(api.tasks.runs, 'getLogEntries')
                    .mockImplementation(() => (recovering ? nextHistory : Promise.resolve(originalHistory)))
                if (drop === 'failed request') {
                    ;(api.tasks.runs.openStream as jest.Mock).mockRejectedValueOnce({ status: 503 })
                }

                jest.useFakeTimers()
                try {
                    logic.actions.bootstrapRun({
                        taskId: 'task-1',
                        runId: 'run-1',
                        justCreatedRun: drop === 'fresh stream',
                    })
                    await flushPromises()
                    logic.actions.pushHumanMessage('Persisted follow-up.')
                    if (drop !== 'failed request') {
                        await MockStream.latest().emitClose()
                    }
                    recovering = true
                    const readsBeforeReconnect = logsSpy.mock.calls.length
                    await jest.advanceTimersByTimeAsync(2000)
                    await flushPromises()
                    expect(logsSpy).toHaveBeenCalledTimes(readsBeforeReconnect)
                    resolveToken(target)
                    await flushPromises()

                    expect(MockStream.latest().options.lastEventId).toBeUndefined()
                    expect(MockStream.latest().options.startLatest).toBe(false)
                    await MockStream.latest().emitMessage(
                        {
                            ...sessionUpdate({
                                sessionUpdate: 'agent_message_chunk',
                                content: { type: 'text', text: 'Reply during recovery.' },
                            }),
                            event_id: 'boot-3',
                        },
                        '1700-3'
                    )
                    await MockStream.latest().emitMessage(savedReply('Live tail.', 'boot-4'), '1700-4')
                    logic.actions.pushHumanMessage('Pending follow-up.')
                    resolveHistory(recoveredHistory)
                    await flushPromises()

                    expect(
                        logic.values.threadItems
                            .filter((item) => item.type === 'assistant_message')
                            .map((item) => item.text)
                    ).toEqual(['Saved reply.', 'Reply during disconnect.', 'Reply during recovery.', 'Live tail.'])
                    expect(
                        logic.values.threadItems
                            .filter((item) => item.type === 'human_message')
                            .map((item) => item.text)
                    ).toEqual(['Persisted follow-up.', 'Pending follow-up.'])
                    expect(logic.values.cumulativeReconnectAttempt).toEqual(1)
                    const readsAfterRecovery = logsSpy.mock.calls.length
                    const recoveredThread = logic.values.threadItems
                    await MockStream.latest().emitClose()
                    await jest.advanceTimersByTimeAsync(2000)
                    await flushPromises()
                    expect(MockStream.latest().options.lastEventId).toEqual('1700-4')
                    expect(logsSpy).toHaveBeenCalledTimes(readsAfterRecovery + 1)
                    expect(logic.values.threadItems).toEqual(recoveredThread)
                } finally {
                    jest.useRealTimers()
                }
            }
        )

        it('recovers the final response after a cursorless drop without consuming an older identical human turn', async () => {
            const runSpy = jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)
            const history = [
                notification('_posthog/user_message', { content: 'Repeat request.' }),
                notification('_posthog/turn_complete', {}),
            ]
            const logsSpy = jest.spyOn(api.tasks.runs, 'getLogEntries').mockResolvedValue(history)
            logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            logic.actions.pushHumanMessage('Repeat request.')
            runSpy.mockResolvedValue({ status: 'completed' } as any)
            logsSpy.mockResolvedValue([
                ...history,
                sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Final response.' } }),
            ])

            await MockStream.latest().emitClose()
            await flushPromises()

            expect(
                logic.values.threadItems.filter((item) => item.type === 'assistant_message').map((item) => item.text)
            ).toEqual(['Final response.'])
            expect(
                logic.values.threadItems.filter((item) => item.type === 'human_message').map((item) => item.text)
            ).toEqual(['Repeat request.', 'Repeat request.'])
            expect(logic.values.currentRunStatus).toEqual('completed')
            expect(logic.values.logBootstrapLoading).toBe(false)
            expect(MockStream.connections).toHaveLength(1)
        })

        it.each(['close', 'reset', 'run replacement'] as const)(
            'discards pending recovery history after %s',
            async (teardown) => {
                jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'in_progress' } as any)
                let resolveHistory!: (entries: StoredLogEntry[]) => void
                jest.spyOn(api.tasks.runs, 'getLogEntries')
                    .mockReturnValueOnce(new Promise((resolve) => (resolveHistory = resolve)))
                    .mockResolvedValue([])
                logic.actions.bootstrapRun({ taskId: 'task-1', runId: 'run-1' })
                await flushPromises()
                const originalStream = MockStream.latest()
                await originalStream.emitMessage(
                    sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Buffered old response.' } }),
                    '1700-1'
                )
                if (teardown === 'close') {
                    logic.actions.closeSse()
                } else if (teardown === 'reset') {
                    logic.actions.reset()
                } else {
                    logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-2' })
                }
                resolveHistory([
                    sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'Stale response.' } }),
                ])
                await flushPromises()

                expect(logic.values.threadItems).toEqual([])
                expect(originalStream.closed).toBe(true)
                if (teardown === 'run replacement') {
                    await MockStream.latest().emitMessage(
                        sessionUpdate({ sessionUpdate: 'agent_message', content: { text: 'New run response.' } }),
                        '1800-1'
                    )
                    expect(
                        logic.values.threadItems
                            .filter((item) => item.type === 'assistant_message')
                            .map((item) => item.text)
                    ).toEqual(['New run response.'])
                }
            }
        )

        describe('resolveStreamTarget', () => {
            it('routes to the proxy when the server resolves a base URL', async () => {
                ;(tasksRunsStreamTokenRetrieve as jest.Mock).mockResolvedValue({
                    token: 'tok-1',
                    stream_base_url: 'https://proxy.example/',
                })
                expect(await resolveStreamTarget('997', 'task-1', 'run-1')).toEqual({
                    baseUrl: 'https://proxy.example/',
                    token: 'tok-1',
                })
                expect(tasksRunsStreamTokenRetrieve).toHaveBeenCalledWith(
                    '997',
                    'task-1',
                    'run-1',
                    { resync: true },
                    { signal: undefined }
                )
            })

            it('falls back to Django when the server resolves no base URL', async () => {
                ;(tasksRunsStreamTokenRetrieve as jest.Mock).mockResolvedValue({
                    token: 'tok-1',
                    stream_base_url: null,
                })
                expect(await resolveStreamTarget('997', 'task-1', 'run-1')).toBeNull()
            })

            it('falls back to Django when minting the token throws', async () => {
                ;(tasksRunsStreamTokenRetrieve as jest.Mock).mockRejectedValue(new Error('forbidden'))
                expect(await resolveStreamTarget('997', 'task-1', 'run-1')).toBeNull()
            })
        })

        it('passes the resolved proxy target to openStream', async () => {
            ;(tasksRunsStreamTokenRetrieve as jest.Mock).mockResolvedValue({
                token: 'tok-1',
                stream_base_url: 'https://proxy.example',
            })

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            expect(tasksRunsStreamTokenRetrieve).toHaveBeenCalledWith(
                '997',
                'task-1',
                'run-1',
                { resync: true },
                { signal: expect.any(AbortSignal) }
            )
            expect(MockStream.latest().options.proxyTarget).toEqual({
                baseUrl: 'https://proxy.example',
                token: 'tok-1',
            })
        })

        it('re-mints the read token and retries once on a 401 from the proxy leg', async () => {
            ;(tasksRunsStreamTokenRetrieve as jest.Mock).mockResolvedValue({
                token: 'tok-1',
                stream_base_url: 'https://proxy.example',
            })
            // The first open fails with an expired-token 401; the retry must mint a fresh token
            // rather than surface an auth error.
            ;(api.tasks.runs.openStream as jest.Mock).mockRejectedValueOnce({ status: 401 })

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()

            expect((tasksRunsStreamTokenRetrieve as jest.Mock).mock.calls.length).toBeGreaterThanOrEqual(2)
            expect(logic.values.sseStatus).toEqual('open')
        })

        it('pauses after five proxy-token remints until manual Retry', async () => {
            jest.useFakeTimers()
            jest.mocked(tasksRunsStreamTokenRetrieve).mockResolvedValue({
                token: 'fake-token',
                stream_base_url: 'https://example.com',
            })
            jest.mocked(api.tasks.runs.openStream).mockRejectedValue({ status: 401 })
            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await jest.advanceTimersByTimeAsync(0)
            expect(tasksRunsStreamTokenRetrieve).toHaveBeenCalledTimes(6)
            expect(logic.values.runConnectionState).toMatchObject({ kind: 'connection_failed', retryable: true })
            await jest.advanceTimersByTimeAsync(120000)
            expect(tasksRunsStreamTokenRetrieve).toHaveBeenCalledTimes(6)
            MockStream.install()
            logic.actions.retryConnection()
            await jest.advanceTimersByTimeAsync(0)
            expect(logic.values.sseStatus).toBe('open')
            expect(tasksRunsStreamTokenRetrieve).toHaveBeenCalledTimes(7)
            jest.useRealTimers()
        })

        it('finalizes on the stream-end sentinel without reconnecting, and clears the resume cursor', async () => {
            jest.mocked(tasksRunsRetrieve).mockResolvedValue({ status: 'completed' } as any)

            logic.actions.openSseForRun({ taskId: 'task-1', runId: 'run-1' })
            await flushPromises()
            const source = MockStream.latest()
            // A live frame seeds the persisted resume cursor.
            await source.emitMessage(notification('_posthog/run_started', {}), '1700-5')
            expect(window.sessionStorage.getItem('posthog-ai:stream-resume:run-1')).toEqual('1700-5')

            const connectionsBefore = MockStream.connections.length
            await source.emitStreamEnd()

            // The sentinel finalizes via a status refetch — no reconnect, and the cursor is dropped so
            // a reload can't try to resume a finished run.
            expect(logic.values.currentRunStatus).toEqual('completed')
            expect(MockStream.connections.length).toEqual(connectionsBefore)
            expect(window.sessionStorage.getItem('posthog-ai:stream-resume:run-1')).toBeNull()
        })
    })
})

// Drain queued microtasks (chained `await`s in async listeners) without relying on timers, so it
// works under both real and fake timers.
async function flushPromises(): Promise<void> {
    for (let i = 0; i < 40; i++) {
        await Promise.resolve()
    }
}
