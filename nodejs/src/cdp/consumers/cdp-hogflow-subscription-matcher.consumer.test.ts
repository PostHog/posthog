import '../../../tests/helpers/mocks/consumer.mock'

import { register } from 'prom-client'

import { HogFlow } from '~/cdp/schema/hogflow'
import { KAFKA_CDP_INTERNAL_EVENTS, KAFKA_EVENTS_JSON } from '~/common/config/kafka-topics'
import { createKafkaConsumer } from '~/common/kafka/consumer'
import { DependencyUnavailableError } from '~/common/utils/db/error'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import * as posthogUtils from '~/common/utils/posthog'

import { createSweepFloorRecord } from '../_tests/fixtures'
import { HogFunctionInvocationGlobals } from '../types'
import * as hogExec from '../utils/hog-exec'
import {
    CdpHogflowSubscriptionMatcherConsumer,
    counterHogflowMatcherEventSkipped,
} from './cdp-hogflow-subscription-matcher.consumer'
import { counterParseError } from './metrics'

jest.mock('./cdp-base.consumer', () => {
    return {
        CdpConsumerBase: class {
            constructor() {}
            async start(): Promise<void> {}
        },
    }
})

jest.mock('pg', () => {
    const Pool = jest.fn(() => ({ on: jest.fn() }))
    return { Pool }
})

type MockRow = {
    id: string
    team_id: number
    function_id: string
    parent_run_id?: string | null
    action_id: string | null
    distinct_id: string | null
    person_id: string | null
    state?: Buffer | null
    scheduled?: string
}

const eventBytecode = (eventName: string): any[] => ['_H', 1, 32, eventName, 32, 'event', 1, 1, 11]

const personPropertyBytecode = (key: string, value: string): any[] => [
    '_H',
    1,
    32,
    value,
    32,
    key,
    32,
    'properties',
    32,
    'person',
    1,
    3,
    11,
]

const makeHogFlow = (overrides: Partial<HogFlow> & { id: string; waitUntil?: boolean }): HogFlow => {
    const { id, team_id, waitUntil = true, ...rest } = overrides
    const waitAction = {
        id: 'wait_node',
        name: 'Wait',
        type: 'wait_until_condition',
        config: {
            events: [
                {
                    filters: {
                        bytecode: eventBytecode('wuc_subscribed'),
                        events: [{ id: 'wuc_subscribed', name: 'wuc_subscribed', type: 'events', order: 0 }],
                    },
                },
            ],
            condition: { filters: null },
            max_wait_duration: '5m',
        },
    }
    return {
        id,
        team_id: team_id ?? 1,
        version: 1,
        status: 'active',
        actions: [
            {
                id: 'trigger_node',
                name: 'Trigger',
                type: 'trigger',
                config: { type: 'event', filters: {} },
            },
            ...(waitUntil ? [waitAction] : []),
            { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
        ],
        edges: [],
        conversion: null,
        ...rest,
    } as unknown as HogFlow
}

const makeGlobals = (overrides: Partial<HogFunctionInvocationGlobals>): HogFunctionInvocationGlobals =>
    ({
        project: { id: 1, name: 'Test', url: '' },
        event: {
            uuid: 'event-uuid',
            event: 'wuc_subscribed',
            distinct_id: 'user-1',
            properties: {},
            elements_chain: '',
            timestamp: new Date().toISOString(),
            url: '',
        },
        person: { id: 'person-uuid-1', properties: {}, name: 'User 1', url: '' },
        ...overrides,
    }) as HogFunctionInvocationGlobals

interface QueryCall {
    sql: string
    params: any[]
}

class MatcherUnderTest extends CdpHogflowSubscriptionMatcherConsumer {
    public calls: QueryCall[] = []
    public findRows: MockRow[] = []
    public watcherRows: MockRow[] = []
    public claimedWatcherIds: string[] | null = null
    public goalRows: {
        id: string
        team_id: number
        hog_flow_id: string
        goal: any
        event_names: string[] | null
        last_live_at: Date
    }[] = []
    public goalsReadGate: Promise<void> | null = null
    public goalsReadQueued = false
    public watcherScanGate: Promise<void> | null = null
    public failGoalsRead = false
    public wakeRows: MockRow[] = []
    public moveRows: MockRow[] = []
    public resumeRows: { id: string; status: string; state?: Buffer | null }[] = []
    public updateRowCount = 0
    public pubSubHandlers: Record<string, (message: any) => void>

    constructor(config: Record<string, unknown> = {}) {
        const pubSubHandlers: Record<string, (message: any) => void> = {}
        super(
            {
                CYCLOTRON_NODE_DATABASE_URL: 'postgres://test',
                CDP_HOGFLOW_SUBSCRIPTION_MATCHER_FILTER_FIRST: 'on',
                CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PINNED_GOALS: 'off',
                ...config,
            } as any,
            {
                pubSub: {
                    on: (channel: string, handler: (message: any) => void) => (pubSubHandlers[channel] = handler),
                },
                postgres: {
                    query: jest.fn(
                        async (_target: unknown, config: { text: string; query_timeout?: number }, params: any[]) => {
                            this.calls.push({ sql: config.text, params })
                            await Promise.race([
                                this.goalsReadGate,
                                new Promise((_, reject) => {
                                    if (this.goalsReadGate && config.query_timeout && !this.goalsReadQueued) {
                                        setTimeout(() => reject(new Error('Query read timeout')), config.query_timeout)
                                    }
                                }),
                            ])
                            if (this.failGoalsRead) {
                                throw new Error('goals read failed')
                            }
                            const rows = this.goalRows.filter((r) => r.last_live_at > params[0])
                            return { rows, rowCount: rows.length }
                        }
                    ),
                },
            } as any
        )
        this.pubSubHandlers = pubSubHandlers
        const dispatch = (sql: string, params: any[]): Promise<{ rows: any[]; rowCount: number }> => {
            if (sql === 'BEGIN' || sql === 'COMMIT' || sql === 'ROLLBACK') {
                return Promise.resolve({ rows: [], rowCount: 0 })
            }
            this.calls.push({ sql, params })
            const farFuture = '2100-01-01T00:00:00.000Z'
            if (sql.startsWith('DELETE FROM conversion_watchers')) {
                const claimed = this.watcherRows
                    .map((r: any) => ({ id: r.id }))
                    .filter((r) => this.claimedWatcherIds === null || this.claimedWatcherIds.includes(r.id))
                return Promise.resolve({ rows: claimed, rowCount: claimed.length })
            }
            if (sql.includes('MIN(created_at)') && this.watcherScanGate) {
                return this.watcherScanGate.then(() => ({ rows: [], rowCount: 0 }))
            }
            if (sql.includes("'watcher' AS source")) {
                const rows = [
                    ...this.watcherRows.map((r) => ({ source: 'watcher', expires_at: farFuture, ...r })),
                    ...this.findRows.map((r) => ({ source: 'parked', scheduled: farFuture, ...r })),
                ]
                return Promise.resolve({ rows, rowCount: rows.length })
            }
            if (sql.includes('FROM conversion_watchers')) {
                const rows = this.watcherRows.map((r) => ({ expires_at: farFuture, ...r }))
                return Promise.resolve({ rows, rowCount: rows.length })
            }
            if (sql.includes('SELECT id, team_id, function_id')) {
                const rows = this.findRows.map((r) => ({ scheduled: farFuture, ...r }))
                return Promise.resolve({ rows, rowCount: rows.length })
            }
            if (sql.includes('SELECT id, state FROM cyclotron_jobs')) {
                return Promise.resolve({ rows: this.wakeRows, rowCount: this.wakeRows.length })
            }
            if (sql.includes('SELECT id, status, state FROM cyclotron_jobs')) {
                return Promise.resolve({ rows: this.resumeRows, rowCount: this.resumeRows.length })
            }
            if (sql.includes('SELECT id, team_id, distinct_id, function_id, action_id, state')) {
                return Promise.resolve({ rows: this.moveRows, rowCount: this.moveRows.length })
            }
            if (sql.startsWith('UPDATE cyclotron_jobs')) {
                return Promise.resolve({ rows: [], rowCount: this.updateRowCount })
            }
            return Promise.resolve({ rows: [], rowCount: 0 })
        }
        ;(this as any).cyclotronPool = {
            query: jest.fn((sql: string | { text: string; values: any[] }, params?: any[]) =>
                typeof sql === 'string' ? dispatch(sql, params ?? []) : dispatch(sql.text, sql.values)
            ),
            connect: jest.fn(() =>
                Promise.resolve({
                    query: jest.fn((sql: string, params: any[]) => dispatch(sql, params)),
                    release: jest.fn(),
                })
            ),
        }
        ;(this as any).deps = {
            teamManager: {
                getTeam: jest.fn().mockResolvedValue({ id: 1, name: 'Test', person_display_name_properties: null }),
            },
        }
        ;(this as any).config = { SITE_URL: 'http://localhost:8000' }
        ;(this as any).hogFlowManager = {
            getHogFlowsForTeams: jest.fn().mockResolvedValue({}),
            getHogFlowsForTeam: jest.fn().mockResolvedValue([]),
        }
        ;(this as any).hogFunctionMonitoringService = {
            queueAppMetric: jest.fn(),
            flush: jest.fn().mockResolvedValue(undefined),
        }
        ;(this as any).invocationResultsService = {
            capturedEventsService: {
                queueEvent: jest.fn().mockResolvedValue(undefined),
                flush: jest.fn().mockResolvedValue(undefined),
            },
        }
    }

    public get queueAppMetricMock(): jest.Mock {
        return (this as any).hogFunctionMonitoringService.queueAppMetric
    }

    public get queueConversionEventMock(): jest.Mock {
        return (this as any).invocationResultsService.capturedEventsService.queueEvent
    }

    public setHogFlows(map: Record<string, HogFlow>): void {
        const byTeam: Record<number, HogFlow[]> = {}
        for (const flow of Object.values(map)) {
            byTeam[flow.team_id] = byTeam[flow.team_id] ?? []
            byTeam[flow.team_id].push(flow)
        }
        ;(this as any).hogFlowManager.getHogFlowsForTeams.mockResolvedValue(byTeam)
        ;(this as any).hogFlowManager.getHogFlowsForTeam.mockImplementation((teamId: number) =>
            Promise.resolve(byTeam[teamId] ?? [])
        )
    }

    public async runWake(invocationGlobals: HogFunctionInvocationGlobals[], source?: string): Promise<void> {
        const now = new Date()
        await (this as any).wakeMatchingWorkflows(invocationGlobals, source ?? 'events', () => now, 1)
    }

    public clearWatcherTimers(): void {
        clearInterval((this as any).watcherTeamsRefreshTimer)
    }
}

const stateBuffer = (state: any): Buffer => Buffer.from(JSON.stringify({ state }))

const rawEvent = (overrides: Record<string, any>): any => ({
    value: Buffer.from(
        JSON.stringify({
            uuid: 'e-uuid',
            event: 'wuc_subscribed',
            team_id: 1,
            distinct_id: 'user-1',
            person_id: 'person-uuid-1',
            timestamp: '2024-01-01 00:00:00.000',
            properties: '{}',
            elements_chain: '',
            ...overrides,
        })
    ),
})

const withTeamIdHeader = (message: any, teamId: number): any => ({
    ...message,
    headers: [{ team_id: Buffer.from(String(teamId)) }],
})

const parseErrorCount = async (error?: string): Promise<number> =>
    (await counterParseError.get()).values
        .filter((v) => error === undefined || v.labels.error === error)
        .reduce((sum, v) => sum + v.value, 0)

const skipCount = async (reason: string): Promise<number> =>
    (await counterHogflowMatcherEventSkipped.get()).values.find((v) => v.labels.reason === reason)?.value ?? 0

const rawPerson = (overrides: Record<string, any>): any => ({
    value: Buffer.from(
        JSON.stringify({
            id: 'person-uuid-1',
            team_id: 1,
            properties: JSON.stringify({ plan: 'enterprise' }),
            is_deleted: 0,
            timestamp: '2024-01-01 00:00:00.000',
            ...overrides,
        })
    ),
})

const rawInternalEvent = (overrides: { team_id?: number; event?: Record<string, any>; person?: any } = {}): any => ({
    value: Buffer.from(
        JSON.stringify({
            team_id: overrides.team_id ?? 1,
            event: {
                uuid: 'evt-uuid-1',
                event: '$insight_alert_firing',
                distinct_id: 'distinct-1',
                properties: {},
                timestamp: '2024-01-01T00:00:00Z',
                ...overrides.event,
            },
            ...(overrides.person !== undefined ? { person: overrides.person } : {}),
        })
    ),
})

const MEMBER_PERSON_ID = '0190b0c4-0000-7000-8000-000000000001'

const rawCohortMembershipChange = (overrides: Record<string, any> = {}): any => ({
    value: Buffer.from(
        JSON.stringify({
            team_id: 1,
            cohort_id: 42,
            person_id: MEMBER_PERSON_ID,
            status: 'entered',
            last_updated: '2024-01-01 00:00:00.000000',
            ...overrides,
        })
    ),
})

const cohortMembershipEvent = (): HogFunctionInvocationGlobals =>
    makeGlobals({
        event: {
            ...makeGlobals({}).event,
            event: '$cohort_membership_changed',
            distinct_id: '',
            properties: { cohort_id: 42, status: 'entered' },
        },
        person: { id: 'person-uuid-1', properties: {}, name: '', url: '' },
    })

const personEmailIsNotSetBytecode = ['_H', 1, 31, 32, 'email', 32, 'properties', 32, 'person', 1, 3, 11]

const invalidTeamIds = [undefined, null, 'abc', 1.5, 3_000_000_000]

describe('CdpHogflowSubscriptionMatcherConsumer', () => {
    let matcher: MatcherUnderTest

    beforeEach(() => {
        matcher = new MatcherUnderTest()
    })

    afterEach(() => {
        matcher.clearWatcherTimers()
    })

    describe('consumer wiring', () => {
        it('reads internal events from the cluster the wakes are produced to, not the events cluster', () => {
            const createConsumer = jest.mocked(createKafkaConsumer)
            createConsumer.mockClear()
            new CdpHogflowSubscriptionMatcherConsumer(
                {
                    CYCLOTRON_NODE_DATABASE_URL: 'postgres://test',
                    CDP_HOGFLOW_SUBSCRIPTION_MATCHER_FILTER_FIRST: 'off',
                    CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PINNED_GOALS: 'off',
                    CDP_INTERNAL_EVENTS_CONSUMER_METADATA_BROKER_LIST: 'cyclotron:9092',
                } as any,
                { pubSub: { on: jest.fn() } } as any
            )
            const byTopic = Object.fromEntries(
                createConsumer.mock.calls.map(([config, rdKafka]) => [config.topic, rdKafka])
            )
            expect(byTopic[KAFKA_CDP_INTERNAL_EVENTS]).toMatchObject({ 'metadata.broker.list': 'cyclotron:9092' })
            expect(byTopic[KAFKA_EVENTS_JSON]?.['metadata.broker.list']).toBeUndefined()
        })

        it('retries a failed watcher refresh within a minute, then waits the full interval after a success', async () => {
            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
            try {
                const pool = (matcher as any).cyclotronPool
                const query = pool.query
                let refreshFails = true
                pool.query = jest.fn((sql: any, params?: any[]) =>
                    refreshFails && typeof sql === 'string' && sql.includes('MIN(created_at)')
                        ? Promise.reject(new Error('db down'))
                        : query(sql, params)
                )
                ;(matcher as any).kafkaConsumer = { connect: jest.fn().mockResolvedValue(undefined) }
                matcher.watcherRows = [
                    { team_id: 7, function_id: 'flow-7', oldest_created_at: '2026-01-01T00:00:00Z' } as any,
                ]
                const admitted = (): boolean => (matcher as any).mayHaveLiveWatchers(7)

                await matcher.start()
                expect(admitted()).toBe(false)

                refreshFails = false
                await jest.advanceTimersByTimeAsync(30_000)
                expect(admitted()).toBe(true)

                matcher.watcherRows = []
                await jest.advanceTimersByTimeAsync(4 * 60_000)
                expect(admitted()).toBe(true)
                await jest.advanceTimersByTimeAsync(90_000)
                expect(admitted()).toBe(false)
            } finally {
                matcher.clearWatcherTimers()
                jest.useRealTimers()
            }
        })

        it.each(['', 'realtime_only_events_json'])(
            'creates the realtime-only events consumer only when its topic is configured (%j)',
            (topic) => {
                const createConsumer = jest.mocked(createKafkaConsumer)
                createConsumer.mockClear()
                new CdpHogflowSubscriptionMatcherConsumer(
                    {
                        CYCLOTRON_NODE_DATABASE_URL: 'postgres://test',
                        CDP_HOGFLOW_SUBSCRIPTION_MATCHER_FILTER_FIRST: 'off',
                        CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PINNED_GOALS: 'off',
                        CDP_HOGFLOW_SUBSCRIPTION_MATCHER_REALTIME_ONLY_EVENTS_TOPIC: topic,
                    } as any,
                    { pubSub: { on: jest.fn() } } as any
                )
                const realtimeOnlyTopics = createConsumer.mock.calls
                    .filter(
                        ([config]) =>
                            config.groupId === 'cdp-hogflow-subscription-matcher-realtime-only-events-consumer'
                    )
                    .map(([config]) => config.topic)
                expect(realtimeOnlyTopics).toEqual(topic ? [topic] : [])
            }
        )

        it.each([
            { waitEventBatch: 'first', woken: true },
            { waitEventBatch: 'second', woken: false },
        ])(
            'judges a held wait event by its own arrival when the wait times out between batches (wait event in the $waitEventBatch batch)',
            async ({ waitEventBatch, woken }) => {
                const firstArrival = Date.parse('2026-11-17T12:00:00Z')
                const coalescing = new MatcherUnderTest({
                    CDP_HOGFLOW_SUBSCRIPTION_MATCHER_EVENTS_COALESCE_MS: 60_000,
                    CONSUMER_MAX_BACKGROUND_TASKS: 2,
                })
                coalescing.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1', team_id: 1 }) })
                coalescing.findRows = [
                    {
                        id: 'job-1',
                        team_id: 1,
                        function_id: 'flow-1',
                        action_id: 'wait_node',
                        distinct_id: 'user-1',
                        person_id: null,
                        scheduled: new Date(firstArrival + 200).toISOString(),
                    },
                ]
                coalescing.wakeRows = [
                    { ...coalescing.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) },
                ]
                coalescing.updateRowCount = 1
                const handleBatch = (coalescing as any).eventsBatchHandler('test')
                const eventFor = (batch: string): any =>
                    rawEvent({ event: batch === waitEventBatch ? 'wuc_subscribed' : 'random_event' })

                let clock = firstArrival
                const now = jest.spyOn(Date, 'now').mockImplementation(() => clock)
                try {
                    const first = await handleBatch([eventFor('first')])
                    clock = firstArrival + 400
                    const second = await handleBatch([eventFor('second')])
                    await Promise.all([first.backgroundTask, second.backgroundTask])
                } finally {
                    now.mockRestore()
                }

                expect(coalescing.calls.some((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))).toBe(woken)
            }
        )

        it('looks up the events of consecutive events batches in one query when coalescing is on', async () => {
            const coalescing = new MatcherUnderTest({
                CDP_HOGFLOW_SUBSCRIPTION_MATCHER_EVENTS_COALESCE_MS: 60_000,
                CONSUMER_MAX_BACKGROUND_TASKS: 2,
            })
            coalescing.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1', team_id: 1 }) })
            const handleBatch = (coalescing as any).eventsBatchHandler('test')

            const results = [
                await handleBatch([rawEvent({ distinct_id: 'user-1', uuid: 'e1' })]),
                await handleBatch([rawEvent({ distinct_id: 'user-2', uuid: 'e2' })]),
            ]
            await Promise.all(results.map((r: { backgroundTask: Promise<void> }) => r.backgroundTask))

            const lookups = coalescing.calls.filter((c) => c.sql.includes('FROM cyclotron_jobs'))
            expect(lookups.map((c) => c.params[1])).toEqual([['user-1', 'user-2']])
        })
    })

    describe('wakeMatchingWorkflows', () => {
        it('is a no-op when no events have person_id', async () => {
            await matcher.runWake([
                makeGlobals({ person: undefined as any, event: { ...makeGlobals({}).event, distinct_id: '' } }),
            ])
            expect(matcher.calls.filter((c) => c.sql.includes('FROM cyclotron_jobs')).map((c) => c.sql)).toHaveLength(0)
        })

        it('passes both distinct_ids and person_ids to the lookup query', async () => {
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1' }) })
            await matcher.runWake([
                makeGlobals({}),
                makeGlobals({
                    event: { ...makeGlobals({}).event, distinct_id: 'user-2', uuid: 'e2' },
                    person: { id: 'person-uuid-2', properties: {}, name: '', url: '' },
                }),
            ])
            const lookup = matcher.calls.find(
                (c) => c.sql.includes('FROM cyclotron_jobs') && c.sql.includes('SELECT id, team_id, function_id')
            )!
            expect(lookup).not.toBeUndefined()
            expect(lookup.params[0]).toEqual([1, 1])
            expect(lookup.params[1]).toEqual(['user-1', 'user-2'])
            expect(lookup.params[2]).toEqual([1, 1])
            expect(lookup.params[3]).toEqual(['person-uuid-1', 'person-uuid-2'])
            expect(lookup.params[4]).toEqual(['flow-1'])
        })

        it('does not constrain the lookup by queue_name so waits parked on any queue are found', async () => {
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1' }) })
            await matcher.runWake([makeGlobals({})])
            const lookup = matcher.calls.find(
                (c) => c.sql.includes('FROM cyclotron_jobs') && c.sql.includes('SELECT id, team_id, function_id')
            )!
            expect(lookup).not.toBeUndefined()
            expect(lookup.sql).not.toContain('queue_name')
        })

        it('correlates team_id with distinct_id so a cross-team pairing is never queried or woken', async () => {
            matcher.setHogFlows({
                'flow-1': makeHogFlow({ id: 'flow-1', team_id: 1 }),
                'flow-2': makeHogFlow({ id: 'flow-2', team_id: 2 }),
            })

            matcher.findRows = [
                {
                    id: 'job-cross',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'bob',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1

            await matcher.runWake([
                makeGlobals({
                    project: { id: 1, name: 'T1', url: '' },
                    event: { ...makeGlobals({}).event, distinct_id: 'alice', uuid: 'e1' },
                    person: undefined,
                }),
                makeGlobals({
                    project: { id: 2, name: 'T2', url: '' },
                    event: { ...makeGlobals({}).event, distinct_id: 'bob', uuid: 'e2' },
                    person: undefined,
                }),
            ])

            const lookup = matcher.calls.find(
                (c) => c.sql.includes('FROM cyclotron_jobs') && c.sql.includes('SELECT id, team_id, function_id')
            )!
            expect(lookup).not.toBeUndefined()
            const pairs = lookup.params[0].map((teamId: number, i: number) => `${teamId}:${lookup.params[1][i]}`)
            expect(pairs).toEqual(['1:alice', '2:bob'])
            expect(pairs).not.toContain('1:bob')
            expect(lookup.sql).toContain('(team_id, distinct_id) IN (SELECT * FROM unnest($1::int[], $2::text[]))')

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeUndefined()
        })

        it('scopes the lookup to qualifying flows, excluding non-wait flows on the same team', async () => {
            matcher.setHogFlows({
                'flow-1': makeHogFlow({ id: 'flow-1' }),
                'flow-2': makeHogFlow({ id: 'flow-2', waitUntil: false }),
            })
            await matcher.runWake([makeGlobals({})])
            const lookup = matcher.calls.find(
                (c) => c.sql.includes('FROM cyclotron_jobs') && c.sql.includes('SELECT id, team_id, function_id')
            )!
            expect(lookup).not.toBeUndefined()
            expect(lookup.params[4]).toEqual(['flow-1'])
        })

        it('skips cyclotron entirely when no team in the batch has a wait_until_condition or conversion goal', async () => {
            await matcher.runWake([makeGlobals({})])
            expect(
                matcher.calls.find(
                    (c) => c.sql.includes('FROM cyclotron_jobs') && c.sql.includes('SELECT id, team_id, function_id')
                )
            ).toBeUndefined()
        })

        it('wakes when the matching event is not the first event in the batch for a distinct_id', async () => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1' }) })

            await matcher.runWake([
                makeGlobals({ event: { ...makeGlobals({}).event, event: 'random_event', uuid: 'e1' } }),
                makeGlobals({ event: { ...makeGlobals({}).event, event: 'wuc_subscribed', uuid: 'e2' } }),
            ])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).not.toBeUndefined()
            expect(update!.params[0]).toEqual(['job-1'])
        })

        it('wakes a job matched by distinct_id (event-triggered scenario)', async () => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1' }) })

            await matcher.runWake([
                makeGlobals({ event: { ...makeGlobals({}).event, timestamp: '2026-01-30T21:00:00.000Z' } }),
            ])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).not.toBeUndefined()
            expect(update!.params[0]).toEqual(['job-1'])
            const newState = parseJSON(update!.params[1][0].toString('utf-8')) as any
            expect(newState.state.currentAction.eventMatched).toBe(true)
            expect(newState.state.currentAction.eventMatchedEvent).toBe('wuc_subscribed')
            expect(newState.state.currentAction.eventMatchedEventUuid).toBe('event-uuid')
            expect(newState.state.currentAction.eventMatchedEventTimestamp).toBe('2026-01-30T21:00:00.000Z')
            expect(newState.state.conversionMatched).toBeUndefined()
        })

        it.each([
            ['only the event that started the run', ['event-uuid'], undefined],
            ['the event that started the run, then a later one', ['event-uuid', 'later-uuid'], 'later-uuid'],
            [
                'the event that started the run twice, then a later one',
                ['event-uuid', 'event-uuid', 'later-uuid'],
                'later-uuid',
            ],
        ])('a batch with %s wakes the job on the first event that did not start the run', async (_, uuids, wokenBy) => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [
                {
                    ...matcher.findRows[0],
                    state: stateBuffer({ event: { uuid: 'event-uuid' }, currentAction: { id: 'wait_node' } }),
                },
            ]
            matcher.updateRowCount = 1
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1' }) })

            await matcher.runWake(uuids.map((uuid) => makeGlobals({ event: { ...makeGlobals({}).event, uuid } })))

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            const woken = update && (parseJSON(update.params[1][0].toString('utf-8')) as any)
            expect(woken?.state.currentAction.eventMatchedEventUuid).toBe(wokenBy)
        })

        it('logs the hogflow id alongside the action id when wait-step bytecode evaluation throws', async () => {
            const errorSpy = jest.spyOn(logger, 'error').mockReturnValue(undefined as any)
            const execSpy = jest.spyOn(hogExec, 'execHog').mockRejectedValue(new Error('boom'))
            const captureSpy = jest.spyOn(posthogUtils, 'captureException').mockReturnValue(undefined as any)

            try {
                matcher.findRows = [
                    {
                        id: 'job-1',
                        team_id: 1,
                        function_id: 'flow-1',
                        action_id: 'wait_node',
                        distinct_id: 'user-1',
                        person_id: null,
                    },
                ]
                matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1' }) })
                await matcher.runWake([makeGlobals({})])

                const errorCall = errorSpy.mock.calls.find((c) => c[1] === 'Bytecode evaluation error')
                expect(errorCall).toBeDefined()
                expect(errorCall![2]).toMatchObject({ hogFlowId: 'flow-1', actionId: 'wait_node' })
                expect(captureSpy).toHaveBeenCalledWith(expect.any(Error), {
                    extra: { hogFlowId: 'flow-1', actionId: 'wait_node' },
                })
            } finally {
                errorSpy.mockRestore()
                execSpy.mockRestore()
                captureSpy.mockRestore()
            }
        })

        it('does not wake when the wait step has events without bytecode (fail-closed)', async () => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1
            const flow = makeHogFlow({ id: 'flow-1' })
            ;(flow.actions as any[])[1].config.events[0].filters.bytecode = []
            matcher.setHogFlows({ 'flow-1': flow })

            await matcher.runWake([makeGlobals({})])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeUndefined()
        })

        it('skips waking a matched job whose state has no currentAction', async () => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({}) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1' }) })

            await matcher.runWake([makeGlobals({})])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeUndefined()
        })

        it('still wakes a job for a conversion match when stepMatched lacks currentAction', async () => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({}) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({
                'flow-1': makeHogFlow({
                    id: 'flow-1',
                    exit_condition: 'exit_on_conversion',
                    conversion: {
                        filters: {},
                        bytecode: [],
                        events: [
                            {
                                filters: {
                                    events: [{ id: 'wuc_subscribed' }],
                                    bytecode: eventBytecode('wuc_subscribed'),
                                },
                            },
                        ],
                    },
                } as any),
            })

            await matcher.runWake([makeGlobals({})])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).not.toBeUndefined()
            const newState = parseJSON(update!.params[1][0].toString('utf-8')) as any
            expect(newState.state.conversionMatched).toBe(true)
            expect(newState.state.currentAction).toBeUndefined()
        })

        it('wakes a job matched by person_id (batch-triggered scenario, distinct_id mismatch)', async () => {
            matcher.findRows = [
                {
                    id: 'job-batch',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: null,
                    person_id: 'person-uuid-1',
                },
            ]
            matcher.wakeRows = [
                {
                    ...matcher.findRows[0],
                    state: stateBuffer({ currentAction: { id: 'wait_node' }, personId: 'person-uuid-1' }),
                },
            ]
            matcher.updateRowCount = 1
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1' }) })

            await matcher.runWake([
                makeGlobals({
                    event: { ...makeGlobals({}).event, distinct_id: 'fresh-distinct-id' },
                    person: { id: 'person-uuid-1', properties: {}, name: '', url: '' },
                }),
            ])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).not.toBeUndefined()
            expect(update!.params[0]).toEqual(['job-batch'])
        })

        it.each([
            [true, 1],
            [false, 2],
        ])(
            'sets conversionMatched and wakes the job when an exit_on_conversion goal fires (combined lookup %s)',
            async (combined, lookupCount) => {
                matcher = new MatcherUnderTest({ CDP_HOGFLOW_SUBSCRIPTION_MATCHER_COMBINED_LOOKUP: combined })
                const flow = makeHogFlow({
                    id: 'flow-1',
                    exit_condition: 'exit_on_conversion',
                    conversion: {
                        events: [
                            {
                                filters: {
                                    bytecode: eventBytecode('wuc_cancelled'),
                                    events: [{ id: 'wuc_cancelled', name: 'wuc_cancelled', type: 'events', order: 0 }],
                                },
                            },
                        ],
                    } as any,
                } as any)
                matcher.findRows = [
                    {
                        id: 'job-c',
                        team_id: 1,
                        function_id: 'flow-1',
                        action_id: 'wait_node',
                        distinct_id: 'user-1',
                        person_id: null,
                    },
                ]
                matcher.wakeRows = [
                    {
                        ...matcher.findRows[0],
                        state: stateBuffer({ currentAction: { id: 'wait_node' }, flowVersion: 1 }),
                    },
                ]
                matcher.updateRowCount = 1
                matcher.watcherRows = [
                    {
                        id: 'watcher-c',
                        team_id: 1,
                        function_id: 'flow-1',
                        run_id: 'run-c',
                        parent_run_id: null,
                        distinct_id: 'user-1',
                        person_id: null,
                        flow_version: 1,
                        goal: { events: [eventBytecode('wuc_cancelled')] },
                        created_at: new Date('2026-11-01T09:15:00Z'),
                    } as any,
                ]
                matcher.setHogFlows({ 'flow-1': flow })

                await matcher.runWake([makeGlobals({ event: { ...makeGlobals({}).event, event: 'wuc_cancelled' } })])

                const wake = matcher.calls.find(
                    (c) => c.sql.startsWith('UPDATE cyclotron_jobs') && c.sql.includes('SET scheduled = NOW()')
                )
                expect(wake).not.toBeUndefined()
                const newState = parseJSON(wake!.params[1][0].toString('utf-8')) as any
                expect(newState.state.conversionMatched).toBe(true)
                expect(matcher.queueAppMetricMock).toHaveBeenCalledWith(
                    expect.objectContaining({ metric_name: 'conversion', app_source_id: 'flow-1' }),
                    'hog_flow'
                )
                const lookups = matcher.calls.filter(
                    (c) =>
                        c.sql.startsWith('SELECT') &&
                        (c.sql.includes('FROM conversion_watchers') ||
                            c.sql.includes("status = 'available' AND scheduled >"))
                )
                expect(lookups).toHaveLength(lookupCount)
            }
        )

        it('does not wake on a conversion match when the workflow does not exit on conversion', async () => {
            const flow = makeHogFlow({
                id: 'flow-1',
                exit_condition: 'exit_only_at_end',
                conversion: {
                    events: [
                        {
                            filters: {
                                bytecode: eventBytecode('wuc_cancelled'),
                                events: [{ id: 'wuc_cancelled', name: 'wuc_cancelled', type: 'events', order: 0 }],
                            },
                        },
                    ],
                } as any,
            } as any)
            matcher.findRows = [
                {
                    id: 'job-c',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({ 'flow-1': flow })

            await matcher.runWake([makeGlobals({ event: { ...makeGlobals({}).event, event: 'wuc_cancelled' } })])

            const wake = matcher.calls.find(
                (c) => c.sql.startsWith('UPDATE cyclotron_jobs') && c.sql.includes('SET scheduled = NOW()')
            )
            expect(wake).toBeUndefined()
            const stateOnly = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(stateOnly).toBeUndefined()
            expect(matcher.queueAppMetricMock).not.toHaveBeenCalled()
        })

        it('does not re-count or update a conversion already counted this run (per-run dedup)', async () => {
            const flow = makeHogFlow({
                id: 'flow-1',
                waitUntil: false,
                exit_condition: 'exit_only_at_end',
                conversion: {
                    events: [
                        {
                            filters: {
                                bytecode: eventBytecode('wuc_cancelled'),
                                events: [{ id: 'wuc_cancelled', name: 'wuc_cancelled', type: 'events', order: 0 }],
                            },
                        },
                    ],
                } as any,
            } as any)
            matcher.findRows = [
                {
                    id: 'job-c',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: null,
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [
                {
                    ...matcher.findRows[0],
                    state: stateBuffer({ currentAction: { id: 'wait_node' }, conversionCounted: true }),
                },
            ]
            matcher.updateRowCount = 1
            matcher.setHogFlows({ 'flow-1': flow })

            await matcher.runWake([makeGlobals({ event: { ...makeGlobals({}).event, event: 'wuc_cancelled' } })])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeUndefined()
            expect(matcher.queueAppMetricMock).not.toHaveBeenCalled()
        })

        it('does not wake on an empty conversion "events" entry (always-true bytecode)', async () => {
            const flow = makeHogFlow({
                id: 'flow-1',
                conversion: { events: [{ filters: { bytecode: ['_H', 1, 29], events: [] } }] } as any,
            } as any)
            matcher.findRows = [
                {
                    id: 'job-c',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({ 'flow-1': flow })

            await matcher.runWake([makeGlobals({ event: { ...makeGlobals({}).event, event: 'unrelated_event' } })])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeUndefined()
        })

        it.each([
            { filterFirst: 'off', case: 'plain filters', lookedUp: true },
            { filterFirst: 'shadow', case: 'plain filters', lookedUp: true },
            { filterFirst: 'on', case: 'plain filters', lookedUp: false },
            { filterFirst: 'on', case: 'a goal that draws a random number', randomGoal: true, lookedUp: true },
            { filterFirst: 'on', case: 'a check over its time budget', overBudget: true, lookedUp: true },
        ])(
            'does not wake when neither step filter nor conversion matches (filter first $filterFirst, $case)',
            async ({ filterFirst, randomGoal, overBudget, lookedUp }) => {
                matcher = new MatcherUnderTest({ CDP_HOGFLOW_SUBSCRIPTION_MATCHER_FILTER_FIRST: filterFirst })
                matcher.findRows = [
                    {
                        id: 'job-1',
                        team_id: 1,
                        function_id: 'flow-1',
                        action_id: 'wait_node',
                        distinct_id: 'user-1',
                        person_id: null,
                    },
                ]
                const randomEvent = ['_H', 1, 32, 'randomFloat', 32, 'never', 11]
                matcher.setHogFlows({
                    'flow-1': makeHogFlow({
                        id: 'flow-1',
                        ...(randomGoal ? { conversion: { events: [{ filters: { bytecode: randomEvent } }] } } : {}),
                    } as any),
                })
                const clock = jest.spyOn(performance, 'now')
                let now = 0
                clock.mockImplementation(() => (overBudget ? (now += 30) : 0))

                await matcher.runWake([makeGlobals({ event: { ...makeGlobals({}).event, event: 'unrelated_event' } })])
                clock.mockRestore()

                const lookup = matcher.calls.find(
                    (c) => c.sql.includes('FROM cyclotron_jobs') && c.sql.startsWith('SELECT')
                )
                expect(lookup !== undefined).toBe(lookedUp)
                const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
                expect(update).toBeUndefined()
            }
        )

        it('does not wake on an empty "events to wait for" entry (always-true bytecode)', async () => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({
                'flow-1': makeHogFlow({
                    id: 'flow-1',
                    actions: [
                        {
                            id: 'trigger_node',
                            name: 'Trigger',
                            type: 'trigger',
                            config: { type: 'event', filters: {} },
                        },
                        {
                            id: 'wait_node',
                            name: 'Wait',
                            type: 'wait_until_condition',
                            config: {
                                events: [{ filters: { bytecode: ['_H', 1, 29], events: [] } }],
                                condition: { filters: null },
                                max_wait_duration: '5m',
                            },
                        },
                        { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                    ],
                } as any),
            })

            await matcher.runWake([makeGlobals({ event: { ...makeGlobals({}).event, event: 'unrelated_event' } })])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeUndefined()
        })

        it('does not wake on an empty property condition (always-true bytecode)', async () => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({
                'flow-1': makeHogFlow({
                    id: 'flow-1',
                    actions: [
                        {
                            id: 'trigger_node',
                            name: 'Trigger',
                            type: 'trigger',
                            config: { type: 'event', filters: {} },
                        },
                        {
                            id: 'wait_node',
                            name: 'Wait',
                            type: 'wait_until_condition',
                            config: {
                                events: [
                                    {
                                        filters: {
                                            bytecode: eventBytecode('wuc_subscribed'),
                                            events: [
                                                {
                                                    id: 'wuc_subscribed',
                                                    name: 'wuc_subscribed',
                                                    type: 'events',
                                                    order: 0,
                                                },
                                            ],
                                        },
                                    },
                                ],
                                condition: { filters: { bytecode: ['_H', 1, 29], properties: [] } },
                                max_wait_duration: '5m',
                            },
                        },
                        { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                    ],
                } as any),
            })

            await matcher.runWake([makeGlobals({ event: { ...makeGlobals({}).event, event: 'unrelated_event' } })])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeUndefined()
        })

        it('skips candidates whose hogflow is not in cache', async () => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'unknown-flow',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.setHogFlows({})

            await matcher.runWake([makeGlobals({})])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeUndefined()
        })

        it('skips wait step that is not a wait_until_condition (and no conversion match)', async () => {
            const flow = makeHogFlow({ id: 'flow-1' })
            ;(flow.actions as any[])[1] = { id: 'delay_node', name: 'Delay', type: 'delay', config: {} }
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'delay_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.setHogFlows({ 'flow-1': flow })

            await matcher.runWake([makeGlobals({})])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeUndefined()
        })

        it('returns no candidates when lookup query returns empty', async () => {
            matcher.findRows = []
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1' }) })

            await matcher.runWake([makeGlobals({})])

            expect(
                matcher.calls.find(
                    (c) => c.sql.includes('FROM cyclotron_jobs') && c.sql.includes('SELECT id, team_id, function_id')
                )
            ).not.toBeUndefined()
            expect(matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))).toBeUndefined()
        })

        it('wakes only matching subset when multiple candidates returned', async () => {
            matcher.findRows = [
                {
                    id: 'job-match',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
                {
                    id: 'job-nomatch',
                    team_id: 1,
                    function_id: 'flow-no-match',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [
                {
                    id: 'job-match',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                    state: stateBuffer({ currentAction: { id: 'wait_node' } }),
                },
            ]
            matcher.updateRowCount = 1

            const noMatchFlow = makeHogFlow({ id: 'flow-no-match' })
            ;(noMatchFlow.actions as any[])[1].config.events[0].filters.bytecode = eventBytecode('something_else')
            ;(noMatchFlow.actions as any[])[1].config.events[0].filters.events[0].id = 'something_else'
            ;(noMatchFlow.actions as any[])[1].config.events[0].filters.events[0].name = 'something_else'

            matcher.setHogFlows({
                'flow-1': makeHogFlow({ id: 'flow-1' }),
                'flow-no-match': noMatchFlow,
            })

            await matcher.runWake([makeGlobals({})])

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).not.toBeUndefined()
            expect(update!.params[0]).toEqual(['job-match'])
        })

        it('propagates processBatch failures through backgroundTask (no swallow)', async () => {
            const failure = new Error('connection refused')
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1' }) })
            ;(matcher as any).cyclotronPool.query = jest.fn().mockRejectedValue(failure)
            ;(matcher as any)._parseKafkaBatch = jest.fn().mockResolvedValue([makeGlobals({})])

            let capturedEachBatch: ((messages: any[]) => Promise<any>) | undefined
            ;(matcher as any).kafkaConsumer = {
                connect: jest.fn((cb: (messages: any[]) => Promise<any>) => {
                    capturedEachBatch = cb
                    return Promise.resolve()
                }),
            }

            await matcher.start()
            const result = await capturedEachBatch!([{ value: Buffer.from('{}') }])

            await expect(result.backgroundTask).rejects.toBe(failure)
        })

        it('does not load state for non-matching candidates (projection-only lookup)', async () => {
            matcher.findRows = [
                {
                    id: 'job-match',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
                {
                    id: 'job-nomatch',
                    team_id: 1,
                    function_id: 'flow-no-match',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [
                {
                    id: 'job-match',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                    state: stateBuffer({ currentAction: { id: 'wait_node' } }),
                },
            ]
            matcher.updateRowCount = 1

            const noMatchFlow = makeHogFlow({ id: 'flow-no-match' })
            ;(noMatchFlow.actions as any[])[1].config.events[0].filters.bytecode = eventBytecode('other')

            matcher.setHogFlows({
                'flow-1': makeHogFlow({ id: 'flow-1' }),
                'flow-no-match': noMatchFlow,
            })

            await matcher.runWake([makeGlobals({})])

            const stateLoad = matcher.calls.find((c) => c.sql.includes('SELECT id, state FROM cyclotron_jobs'))
            expect(stateLoad).not.toBeUndefined()
            expect(stateLoad!.params[0]).toEqual(['job-match'])
        })
    })

    describe('_parseKafkaBatch', () => {
        beforeEach(() => {
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1', team_id: 1 }) })
        })

        const teamIdSources = [
            { source: 'the body', withSource: (message: any): any => message },
            { source: 'the team id header', withSource: (message: any): any => withTeamIdHeader(message, 1) },
        ]

        it.each(teamIdSources)(
            'keeps events with a distinct_id but no person_id, drops events with neither (team id from $source)',
            async ({ withSource }) => {
                const result = await (matcher as any)._parseKafkaBatch(
                    [
                        rawEvent({ person_id: '', distinct_id: 'only-distinct' }),
                        rawEvent({ person_id: '', distinct_id: '' }),
                        rawEvent({ person_id: 'person-uuid-1', distinct_id: 'user-1' }),
                    ].map(withSource)
                )

                const distinctIds = result.map((g: HogFunctionInvocationGlobals) => g.event.distinct_id).sort()
                expect(distinctIds).toEqual(['only-distinct', 'user-1'])

                const distinctOnly = result.find(
                    (g: HogFunctionInvocationGlobals) => g.event.distinct_id === 'only-distinct'
                )!
                expect(distinctOnly.person).toBeUndefined()
            }
        )

        it('skips events whose team has no actionable flow before paying for getTeam + conversion', async () => {
            const getTeam = (matcher as any).deps.teamManager.getTeam
            const noActionableFlowBefore = await skipCount('no_actionable_flow')

            const result = await (matcher as any)._parseKafkaBatch([
                rawEvent({ team_id: 2, distinct_id: 'user-2' }),
                rawEvent({ team_id: 1, distinct_id: 'user-1' }),
                rawEvent({ team_id: 2, distinct_id: 'user-3' }),
                rawEvent({ team_id: 1, distinct_id: 'user-4' }),
            ])

            expect(result.map((g: HogFunctionInvocationGlobals) => g.project.id)).toEqual([1, 1])
            expect(getTeam).toHaveBeenCalledTimes(1)
            expect(getTeam).toHaveBeenCalledWith(1)
            expect(await skipCount('no_actionable_flow')).toBe(noActionableFlowBefore + 2)
        })

        it.each(teamIdSources)(
            'drops a captured $cohort_membership_changed event, so a client cannot fake a cohort join (team id from $source)',
            async ({ withSource }) => {
                const result = await (matcher as any)._parseKafkaBatch(
                    [rawEvent({ event: '$cohort_membership_changed' }), rawEvent({})].map(withSource)
                )

                expect(result.map((g: HogFunctionInvocationGlobals) => g.event.event)).toEqual(['wuc_subscribed'])
            }
        )

        it('leaves the body unread when the team id header names a team with no actionable flow', async () => {
            const parseErrorsBefore = await parseErrorCount()
            const noActionableFlowBefore = await skipCount('no_actionable_flow')
            const unreadable = withTeamIdHeader({ value: Buffer.from('{') }, 2)

            const result = await (matcher as any)._parseKafkaBatch([unreadable, rawEvent({})])

            expect(result.map((g: HogFunctionInvocationGlobals) => g.project.id)).toEqual([1])
            expect(await parseErrorCount()).toBe(parseErrorsBefore)
            expect(await skipCount('no_actionable_flow')).toBe(noActionableFlowBefore + 1)
        })

        it('skips an event whose body names a different team than its header', async () => {
            const mismatchesBefore = await parseErrorCount('team_id_header_mismatch')
            const mismatched = withTeamIdHeader(rawEvent({ team_id: 2 }), 1)

            const result = await (matcher as any)._parseKafkaBatch([mismatched])

            expect(result).toEqual([])
            expect(await parseErrorCount('team_id_header_mismatch')).toBe(mismatchesBefore + 1)
        })
    })

    describe('_parseCohortMembershipBatch', () => {
        beforeEach(() => {
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1', team_id: 1 }) })
        })

        it('maps a join to a $cohort_membership_changed event keyed on person_id, and skips backfills and control records', async () => {
            const parseErrors = async (): Promise<number> =>
                (await counterParseError.get()).values.reduce((sum, v) => sum + v.value, 0)
            const parseErrorsBefore = await parseErrors()

            const result = await (matcher as any)._parseCohortMembershipBatch([
                rawCohortMembershipChange({ origin: 'seed' }),
                { value: Buffer.from(JSON.stringify(createSweepFloorRecord({ cohort_id: 42 }))) },
                rawCohortMembershipChange(),
            ])

            expect(await parseErrors()).toBe(parseErrorsBefore)
            expect(result).toHaveLength(1)
            const globals = result[0] as HogFunctionInvocationGlobals
            expect(globals.event).toMatchObject({
                event: '$cohort_membership_changed',
                distinct_id: '',
                properties: { cohort_id: 42, status: 'entered' },
            })
            expect(globals.person?.id).toBe(MEMBER_PERSON_ID)
        })
    })

    describe('_parsePersonBatch', () => {
        beforeEach(() => {
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1', team_id: 1 }) })
        })

        it('maps a person mutation to $person_updated globals keyed on person_id only', async () => {
            const result = await (matcher as any)._parsePersonBatch([rawPerson({})])

            expect(result).toHaveLength(1)
            const globals = result[0] as HogFunctionInvocationGlobals
            expect(globals.event.event).toBe('$person_updated')
            expect(globals.event.distinct_id).toBe('')
            expect(globals.person?.id).toBe('person-uuid-1')
            expect(globals.person?.properties).toEqual({ plan: 'enterprise' })
        })

        it('skips deleted persons, persons with no id, and persons whose team has no actionable flow', async () => {
            const getTeam = (matcher as any).deps.teamManager.getTeam

            const result = await (matcher as any)._parsePersonBatch([
                rawPerson({ is_deleted: 1 }),
                rawPerson({ id: '' }),
                rawPerson({ team_id: 2 }),
                rawPerson({}),
            ])

            expect(result.map((g: HogFunctionInvocationGlobals) => g.person?.id)).toEqual(['person-uuid-1'])
            expect(getTeam).toHaveBeenCalledTimes(1)
            expect(getTeam).toHaveBeenCalledWith(1)
        })

        it('skips a person whose team cannot be loaded', async () => {
            ;(matcher as any).deps.teamManager.getTeam = jest.fn().mockResolvedValue(null)

            const result = await (matcher as any)._parsePersonBatch([rawPerson({})])

            expect(result).toEqual([])
        })
    })

    describe('_parseInternalEventsBatch', () => {
        beforeEach(() => {
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1', team_id: 1 }) })
        })

        it('maps an internal event to globals keyed on distinct_id', async () => {
            const result = await (matcher as any)._parseInternalEventsBatch([rawInternalEvent()])

            expect(result).toHaveLength(1)
            const globals = result[0] as HogFunctionInvocationGlobals
            expect(globals.event.event).toBe('$insight_alert_firing')
            expect(globals.event.distinct_id).toBe('distinct-1')
        })

        it('skips events with no identifiers and no-flow teams, but keeps a person-only event', async () => {
            const result = await (matcher as any)._parseInternalEventsBatch([
                rawInternalEvent({ event: { distinct_id: '' } }),
                rawInternalEvent({ team_id: 2 }),
                rawInternalEvent({ event: { distinct_id: '' }, person: { id: 'person-1', properties: {} } }),
            ])

            expect(result).toHaveLength(1)
            expect((result[0] as HogFunctionInvocationGlobals).person?.id).toBe('person-1')
        })

        it('skips an event whose team cannot be loaded', async () => {
            ;(matcher as any).deps.teamManager.getTeam = jest.fn().mockResolvedValue(null)

            const result = await (matcher as any)._parseInternalEventsBatch([rawInternalEvent()])

            expect(result).toEqual([])
        })
    })

    describe('message and lookup failures', () => {
        const invalidTeamIdParseErrors = async (): Promise<number> =>
            (await counterParseError.get()).values.find((v) => v.labels.error === 'invalid_team_id')?.value ?? 0
        const invalidTeamIdSkips = async (): Promise<number> =>
            (await counterHogflowMatcherEventSkipped.get()).values.find((v) => v.labels.reason === 'invalid_team_id')
                ?.value ?? 0

        beforeEach(() => {
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1', team_id: 1 }) })
            const getHogFlowsForTeam = (matcher as any).hogFlowManager.getHogFlowsForTeam
            const flowsForTeam = getHogFlowsForTeam.getMockImplementation()
            getHogFlowsForTeam.mockImplementation((teamId: unknown) =>
                teamId === 1 ? flowsForTeam(teamId) : Promise.reject(new Error('invalid input syntax for type integer'))
            )
        })

        it.each([
            ...invalidTeamIds.flatMap((teamId) => [
                {
                    name: `an event with team_id ${teamId}`,
                    parse: '_parseKafkaBatch',
                    bad: rawEvent({ team_id: teamId }),
                    good: rawEvent({}),
                    expectedInvalidTeamIdSkips: 1,
                },
                {
                    name: `a person with team_id ${teamId}`,
                    parse: '_parsePersonBatch',
                    bad: rawPerson({ team_id: teamId }),
                    good: rawPerson({}),
                    expectedInvalidTeamIdSkips: 1,
                },
            ]),
            ...invalidTeamIds
                .filter((teamId) => typeof teamId === 'number')
                .flatMap((teamId) => [
                    {
                        name: `an internal event with team_id ${teamId}`,
                        parse: '_parseInternalEventsBatch',
                        bad: rawInternalEvent({ team_id: teamId }),
                        good: rawInternalEvent(),
                        expectedInvalidTeamIdSkips: 1,
                    },
                    {
                        name: `a cohort membership change with team_id ${teamId}`,
                        parse: '_parseCohortMembershipBatch',
                        bad: rawCohortMembershipChange({ team_id: teamId }),
                        good: rawCohortMembershipChange(),
                        expectedInvalidTeamIdSkips: 1,
                    },
                ]),
            {
                name: 'an event that is not JSON',
                parse: '_parseKafkaBatch',
                bad: { value: Buffer.from('not json') },
                good: rawEvent({}),
                expectedInvalidTeamIdSkips: 0,
            },
            {
                name: 'an event whose properties are not JSON',
                parse: '_parseKafkaBatch',
                bad: rawEvent({ properties: 'not json' }),
                good: rawEvent({}),
                expectedInvalidTeamIdSkips: 0,
            },
            {
                name: 'a person whose properties are not JSON',
                parse: '_parsePersonBatch',
                bad: rawPerson({ properties: 'not json' }),
                good: rawPerson({}),
                expectedInvalidTeamIdSkips: 0,
            },
            {
                name: 'an internal event without its required event',
                parse: '_parseInternalEventsBatch',
                bad: { value: Buffer.from(JSON.stringify({ team_id: 1 })) },
                good: rawInternalEvent(),
                expectedInvalidTeamIdSkips: 0,
            },
        ])('skips $name and keeps the rest of the batch', async ({ parse, bad, good, expectedInvalidTeamIdSkips }) => {
            const parseErrorsBefore = await invalidTeamIdParseErrors()
            const skipsBefore = await invalidTeamIdSkips()

            const result = await (matcher as any)[parse]([bad, good])

            expect(result).toHaveLength(1)
            expect(await invalidTeamIdParseErrors()).toBe(parseErrorsBefore)
            expect(await invalidTeamIdSkips()).toBe(skipsBefore + expectedInvalidTeamIdSkips)
        })

        const streams = [
            { stream: 'events', consumer: 'kafkaConsumer', message: rawEvent({}) },
            { stream: 'realtime-only events', consumer: 'realtimeOnlyEventsKafkaConsumer', message: rawEvent({}) },
            { stream: 'person', consumer: 'personKafkaConsumer', message: rawPerson({}) },
            { stream: 'internal events', consumer: 'internalEventsKafkaConsumer', message: rawInternalEvent() },
            {
                stream: 'cohort membership',
                consumer: 'cohortMembershipKafkaConsumer',
                message: rawCohortMembershipChange(),
            },
        ]
        const lookupFailures = [
            {
                lookup: 'the team lookup hits a retriable Postgres error',
                fail: (m: MatcherUnderTest): Error => {
                    const error = new DependencyUnavailableError(
                        'connection reset',
                        'Postgres',
                        new Error('ECONNRESET')
                    )
                    ;(m as any).deps.teamManager.getTeam.mockRejectedValueOnce(error)
                    return error
                },
            },
            {
                lookup: 'the hog flow lookup hits a statement timeout',
                fail: (m: MatcherUnderTest): Error => {
                    const error = new Error('canceling statement due to statement timeout')
                    ;(m as any).hogFlowManager.getHogFlowsForTeam.mockRejectedValueOnce(error)
                    return error
                },
            },
        ]

        it.each(streams.flatMap((s) => lookupFailures.map((f) => ({ ...s, ...f }))))(
            'fails the $stream batch when $lookup, and processes the event when the batch is read again',
            async ({ consumer, message, fail }) => {
                const connect = jest.fn().mockResolvedValue(undefined)
                ;(matcher as any)[consumer] = { connect }
                await matcher.start()
                const handleBatch = connect.mock.calls[0][0]
                const processBatch = jest.spyOn(matcher, 'processBatch')
                const error = fail(matcher)

                await expect(handleBatch([message])).rejects.toBe(error)
                expect(processBatch).not.toHaveBeenCalled()

                const { backgroundTask } = await handleBatch([message])
                await backgroundTask
                expect(processBatch.mock.calls[0].slice(0, 2)).toEqual([
                    [expect.objectContaining({ project: expect.objectContaining({ id: 1 }) })],
                    expect.any(String),
                ])
            }
        )
    })

    describe('_parsePersonDistinctIdBatch', () => {
        const rawMove = (overrides: Record<string, any> = {}): any => ({
            value: Buffer.from(
                JSON.stringify({
                    team_id: 1,
                    distinct_id: 'anon-did',
                    person_id: 'survivor-uuid',
                    version: 2,
                    is_deleted: 0,
                    ...overrides,
                })
            ),
        })

        it('maps a version>0 repoint to its distinct_id + survivor person', () => {
            const result = (matcher as any)._parsePersonDistinctIdBatch([rawMove()])
            expect(result).toEqual([{ teamId: 1, distinctId: 'anon-did', newPersonId: 'survivor-uuid', version: 2 }])
        })

        it('admits a version-0 first mapping, which a wait parked with no person needs', () => {
            const result = (matcher as any)._parsePersonDistinctIdBatch([rawMove({ version: 0 })])
            expect(result).toEqual([{ teamId: 1, distinctId: 'anon-did', newPersonId: 'survivor-uuid', version: 0 }])
        })

        it('drops deletions, missing-id, versionless, invalid-team and malformed messages', () => {
            const result = (matcher as any)._parsePersonDistinctIdBatch([
                rawMove({ is_deleted: 1 }),
                rawMove({ person_id: '' }),
                rawMove({ version: null }),
                ...invalidTeamIds.map((teamId) => rawMove({ team_id: teamId })),
                { value: Buffer.from('not json') },
                rawMove(),
            ])
            expect(result).toEqual([{ teamId: 1, distinctId: 'anon-did', newPersonId: 'survivor-uuid', version: 2 }])
        })
    })

    describe('processMoveBatch', () => {
        beforeEach(() => {
            matcher.setHogFlows({ 'flow-1': makeHogFlow({ id: 'flow-1', team_id: 1 }) })
        })

        const parkedWaitRow = (overrides: Record<string, any> = {}): any => ({
            id: 'job-1',
            team_id: 1,
            distinct_id: 'anon-did',
            function_id: 'flow-1',
            action_id: 'wait_node',
            state: Buffer.from(JSON.stringify({ state: { personId: 'old-uuid' } })),
            ...overrides,
        })

        const lastUpdate = (): QueryCall | undefined =>
            matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))

        it('re-keys a parked wait onto the survivor (person_id column + state.personId)', async () => {
            matcher.moveRows = [parkedWaitRow()]
            await matcher.processMoveBatch([
                { teamId: 1, distinctId: 'anon-did', newPersonId: 'survivor-uuid', version: 2 },
            ])

            const update = lastUpdate()
            expect(update).toBeDefined()
            expect(update!.params[1]).toEqual(['survivor-uuid'])
            const newState = parseJSON((update!.params[2][0] as Buffer).toString('utf-8')) as any
            expect(newState.state.personId).toBe('survivor-uuid')
            expect(update!.sql).toContain('scheduled = NOW()')
        })

        it('re-keys onto the highest-version survivor when a batch chains merges out of order', async () => {
            matcher.moveRows = [parkedWaitRow()]
            await matcher.processMoveBatch([
                { teamId: 1, distinctId: 'anon-did', newPersonId: 'survivor-B', version: 3 },
                { teamId: 1, distinctId: 'anon-did', newPersonId: 'intermediate-A', version: 2 },
            ])

            expect(lastUpdate()!.params[1]).toEqual(['survivor-B'])
        })

        it('rejects an older repoint that arrives in a later batch than a newer one already applied', async () => {
            matcher.moveRows = [
                parkedWaitRow({
                    state: Buffer.from(
                        JSON.stringify({ state: { personId: 'survivor-B', personIdRepointVersion: 3 } })
                    ),
                }),
            ]
            await matcher.processMoveBatch([
                { teamId: 1, distinctId: 'anon-did', newPersonId: 'obsolete-A', version: 2 },
            ])

            expect(lastUpdate()).toBeUndefined()
        })

        it('skips a job parked on a delay step and scopes the lock to wait actions only', async () => {
            const flow = makeHogFlow({ id: 'flow-1', team_id: 1 })
            flow.actions.push({
                id: 'delay_node',
                name: 'Delay',
                type: 'delay',
                config: { delay_duration: '1h' },
            } as any)
            matcher.setHogFlows({ 'flow-1': flow })

            matcher.moveRows = [parkedWaitRow({ action_id: 'delay_node' })]
            await matcher.processMoveBatch([
                { teamId: 1, distinctId: 'anon-did', newPersonId: 'survivor-uuid', version: 2 },
            ])

            expect(lastUpdate()).toBeUndefined()
            const select = matcher.calls.find((c) =>
                c.sql.includes('SELECT id, team_id, distinct_id, function_id, action_id, state')
            )!
            expect(select.params[3]).toEqual(['wait_node'])
        })

        it('anchors a wait that parked before its distinct_id had a person', async () => {
            matcher.moveRows = [
                parkedWaitRow({
                    person_id: null,
                    state: Buffer.from(JSON.stringify({ state: { currentAction: { id: 'wait_node' } } })),
                }),
            ]

            await matcher.processMoveBatch([
                { teamId: 1, distinctId: 'anon-did', newPersonId: 'first-person-uuid', version: 0 },
            ])

            const update = lastUpdate()
            expect(update).toBeDefined()
            expect(update!.params[1]).toEqual(['first-person-uuid'])
            const newState = parseJSON((update!.params[2][0] as Buffer).toString('utf-8')) as any
            expect(newState.state.personId).toBe('first-person-uuid')
            expect(update!.sql).toContain('scheduled = NOW()')
            expect(newState.state.currentAction?.rekeyWake).toBeUndefined()
            expect(newState.state.currentAction?.anchorWake).toBe(true)
        })

        it('scopes a first mapping to jobs with no anchor, leaving anchored waits alone', async () => {
            matcher.moveRows = [parkedWaitRow({ person_id: null, state: Buffer.from(JSON.stringify({ state: {} })) })]

            await matcher.processMoveBatch([
                { teamId: 1, distinctId: 'anon-did', newPersonId: 'first-person-uuid', version: 0 },
            ])

            const select = matcher.calls.find(
                (c) =>
                    c.sql.includes('SELECT id, team_id, distinct_id, function_id, action_id, state') &&
                    c.sql.includes('person_id IS NULL')
            )
            expect(select).toBeDefined()
        })

        it('keeps a repoint able to rewrite an existing anchor', async () => {
            matcher.moveRows = [
                parkedWaitRow({
                    state: Buffer.from(
                        JSON.stringify({ state: { personId: 'old-uuid', currentAction: { id: 'wait_node' } } })
                    ),
                }),
            ]

            await matcher.processMoveBatch([
                { teamId: 1, distinctId: 'anon-did', newPersonId: 'survivor-uuid', version: 2 },
            ])

            const select = matcher.calls.find((c) =>
                c.sql.includes('SELECT id, team_id, distinct_id, function_id, action_id, state')
            )!
            expect(select.sql).not.toContain('person_id IS NULL')
            const update = lastUpdate()!
            expect(update.params[1]).toEqual(['survivor-uuid'])
            const newState = parseJSON((update.params[2][0] as Buffer).toString('utf-8')) as any
            expect(newState.state.currentAction.rekeyWake).toBe(true)
        })

        it('scopes the watcher re-key so a first mapping only fills an empty anchor', async () => {
            await matcher.processMoveBatch([
                { teamId: 1, distinctId: 'anon-did', newPersonId: 'first-person-uuid', version: 0 },
            ])

            const rekey = matcher.calls.find((c) => c.sql.startsWith('UPDATE conversion_watchers'))
            expect(rekey).toBeDefined()
            expect(rekey!.sql).toContain('w.person_id IS NULL')
            expect(rekey!.params[3]).toEqual([0])
        })

        it('propagates a watcher re-key failure instead of swallowing it', async () => {
            const failure = new Error('connection refused')
            ;(matcher as any).cyclotronPool.query = jest.fn().mockRejectedValue(failure)

            await expect(
                matcher.processMoveBatch([
                    { teamId: 1, distinctId: 'anon-did', newPersonId: 'survivor-uuid', version: 0 },
                ])
            ).rejects.toBe(failure)
        })
    })

    describe('conversion watchers', () => {
        const watcher = (overrides: Record<string, any> = {}): any => ({
            id: 'watcher-1',
            team_id: 1,
            function_id: 'flow-1',
            run_id: 'run-1',
            parent_run_id: null,
            distinct_id: 'user-1',
            person_id: null,
            flow_version: 1,
            goal: { events: [eventBytecode('wuc_cancelled')] },
            created_at: new Date('2026-11-01T09:15:00Z'),
            ...overrides,
        })

        const cancelledEvent = (): HogFunctionInvocationGlobals =>
            makeGlobals({ event: { ...makeGlobals({}).event, event: 'wuc_cancelled' } })

        beforeEach(() => {
            ;(matcher as any).liveWatcherFlowsByTeam = new Map([[1, new Map([['flow-1', 0]])]])
        })

        const flowEditedAt = Date.parse('2026-11-01T00:00:00Z')
        const hours = (n: number): number => n * 60 * 60 * 1000

        const goalFlow = (teamId: number, conversion?: any): HogFlow =>
            makeHogFlow({
                id: `goal-flow-${teamId}`,
                team_id: teamId,
                waitUntil: false,
                updated_at: flowEditedAt,
                conversion: conversion ?? {
                    events: [
                        {
                            filters: {
                                bytecode: eventBytecode('wuc_cancelled'),
                                events: [{ id: 'wuc_cancelled', name: 'wuc_cancelled', type: 'events', order: 0 }],
                            },
                        },
                    ],
                },
            })

        it.each([
            {
                name: 'a goal-flow team the last refresh has not seen',
                liveWatchers: [],
                flows: [goalFlow(1)],
                expectedPairs: [[1], ['user-1'], [1], ['person-uuid-1']],
            },
            {
                name: 'only the teams that can have a watcher',
                liveWatchers: [[1, 'paused-flow', flowEditedAt]],
                flows: [makeHogFlow({ id: 'wait-flow-2', team_id: 2 })],
                expectedPairs: [[1], ['user-1'], [1], ['person-uuid-1']],
            },
            {
                name: 'nothing when no team can have a watcher',
                liveWatchers: [],
                flows: [makeHogFlow({ id: 'wait-flow-1' }), makeHogFlow({ id: 'wait-flow-2', team_id: 2 })],
                expectedPairs: null,
            },
            {
                name: 'a team whose flows changed since the last refresh',
                liveWatchers: [],
                flows: [],
                flowsChanged: 'after refresh',
                expectedPairs: [[1], ['user-1'], [1], ['person-uuid-1']],
            },
            {
                name: 'an hour after a flow change the last refresh already saw',
                liveWatchers: [],
                flows: [],
                flowsChanged: 'before refresh',
                expectedPairs: [[1], ['user-1'], [1], ['person-uuid-1']],
            },
            {
                name: 'nothing once that hour has passed',
                liveWatchers: [],
                flows: [],
                flowsChanged: 'over an hour before refresh',
                expectedPairs: null,
            },
            {
                name: 'nothing for an event no goal names',
                liveWatchers: [[1, 'goal-flow-1', flowEditedAt + hours(2)]],
                flows: [goalFlow(1)],
                eventName: 'wuc_other',
                expectedPairs: null,
            },
            {
                name: 'any event when a watcher predates the last edit of its flow',
                liveWatchers: [[1, 'goal-flow-1', flowEditedAt + hours(0.5)]],
                flows: [goalFlow(1)],
                eventName: 'wuc_other',
                expectedPairs: [[1], ['user-1'], [1], ['person-uuid-1']],
            },
            {
                name: 'any event when a watcher belongs to a flow the cache does not hold',
                liveWatchers: [
                    [1, 'goal-flow-1', flowEditedAt + hours(2)],
                    [1, 'paused-flow', flowEditedAt + hours(2)],
                ],
                flows: [goalFlow(1)],
                eventName: 'wuc_other',
                expectedPairs: [[1], ['user-1'], [1], ['person-uuid-1']],
            },
            {
                name: 'any event for a property goal',
                liveWatchers: [],
                flows: [goalFlow(1, { filters: [{ key: 'plan' }], bytecode: ['_H', 1, 29], events: [] })],
                eventName: 'wuc_other',
                expectedPairs: [[1], ['user-1'], [1], ['person-uuid-1']],
            },
            {
                name: 'nothing for an event a goal on an action does not match',
                liveWatchers: [],
                flows: [
                    goalFlow(1, {
                        events: [{ filters: { bytecode: eventBytecode('wuc_cancelled'), actions: [{ id: 7 }] } }],
                    }),
                ],
                eventName: 'wuc_other',
                expectedPairs: null,
            },
        ])('looks up watchers for $name', async ({ liveWatchers, flows, flowsChanged, eventName, expectedPairs }) => {
            if (flowsChanged === 'before refresh' || flowsChanged === 'over an hour before refresh') {
                matcher.pubSubHandlers['reload-hog-flows']({ teamId: 1, hogFlowIds: ['goal-flow-1'] })
            }
            const now = jest.spyOn(Date, 'now')
            if (flowsChanged === 'over an hour before refresh') {
                now.mockReturnValue(Date.now() + hours(2))
            }
            await (matcher as any).refreshTeamsWithLiveWatchers()
            now.mockRestore()
            if (flowsChanged === 'after refresh') {
                matcher.pubSubHandlers['reload-hog-flows']({ teamId: 1, hogFlowIds: ['goal-flow-1'] })
            }
            const liveWatcherFlowsByTeam = new Map<number, Map<string, number>>()
            for (const [teamId, functionId, oldestCreatedAt] of liveWatchers as [number, string, number][]) {
                liveWatcherFlowsByTeam.set(
                    teamId,
                    (liveWatcherFlowsByTeam.get(teamId) ?? new Map()).set(functionId, oldestCreatedAt)
                )
            }
            ;(matcher as any).liveWatcherFlowsByTeam = liveWatcherFlowsByTeam
            matcher.setHogFlows(Object.fromEntries(flows.map((flow) => [flow.id, flow])))
            matcher.calls = []

            await matcher.runWake([
                makeGlobals({ event: { ...makeGlobals({}).event, event: eventName ?? 'wuc_cancelled' } }),
                makeGlobals({
                    project: { id: 2, name: 'Other', url: '' },
                    event: { ...makeGlobals({}).event, event: 'wuc_cancelled', distinct_id: 'user-2' },
                    person: { id: 'person-uuid-2', properties: {}, name: 'User 2', url: '' },
                }),
            ])

            const lookup = matcher.calls.find(
                (c) => c.sql.includes('FROM conversion_watchers') && !c.sql.startsWith('DELETE')
            )
            expect(lookup?.params.slice(0, 4) ?? null).toEqual(expectedPairs)
        })

        describe('with the goal lookups gated on every goal a flow has had', () => {
            const minutes = (n: number): number => n * 60 * 1000
            let nextGoalId = 0
            const pinnedGoal = (
                functionId: string,
                eventName: string,
                liveMinutesAgo = 30,
                eventNames: string[] | null = [eventName]
            ): any => ({
                id: `goal-${nextGoalId++}`,
                team_id: 1,
                hog_flow_id: functionId,
                goal: { events: [eventBytecode(eventName)] },
                event_names: eventNames,
                last_live_at: new Date(Date.now() - minutes(liveMinutesAgo)),
            })
            const eventNamed = (event: string): HogFunctionInvocationGlobals =>
                makeGlobals({ event: { ...makeGlobals({}).event, event } })
            const watcherLookup = (m: MatcherUnderTest): QueryCall | undefined =>
                m.calls.find((c) => c.sql.includes('FROM conversion_watchers') && !c.sql.startsWith('DELETE'))
            const lookedUpPairs = [[1], ['user-1'], [1], ['person-uuid-1']]
            const gatedMatcher = async (goals: any[], flows: HogFlow[]): Promise<MatcherUnderTest> => {
                const gated = new MatcherUnderTest({ CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PINNED_GOALS: 'on' })
                gated.goalRows = goals
                gated.watcherRows = [
                    watcher({ function_id: 'paused-flow', oldest_created_at: new Date(flowEditedAt).toISOString() }),
                ]
                gated.setHogFlows(Object.fromEntries(flows.map((flow) => [flow.id, flow])))
                await (gated as any).refreshWatcherState()
                return gated
            }
            const wake = async (gated: MatcherUnderTest, eventName: string): Promise<unknown> => {
                gated.calls = []
                await gated.runWake([eventNamed(eventName)])
                return watcherLookup(gated)?.params.slice(0, 4) ?? null
            }

            it.each([
                {
                    name: 'an event that meets a goal only an earlier version of the flow had',
                    goals: [pinnedGoal('goal-flow-1', 'wuc_upgraded')],
                    flows: [goalFlow(1)],
                    eventName: 'wuc_upgraded',
                    lookedUp: true,
                },
                {
                    name: "an event that meets the flow's current goal before the goals have it",
                    goals: [],
                    flows: [goalFlow(1)],
                    eventName: 'wuc_cancelled',
                    lookedUp: true,
                },
                {
                    name: 'the goal of a paused flow the cache does not hold',
                    goals: [pinnedGoal('paused-flow', 'wuc_upgraded')],
                    flows: [],
                    eventName: 'wuc_upgraded',
                    lookedUp: true,
                },
                {
                    name: 'nothing for a goal whose event names leave the event out, without running it',
                    goals: [pinnedGoal('paused-flow', 'wuc_other', 30, ['wuc_upgraded'])],
                    flows: [],
                    eventName: 'wuc_other',
                    lookedUp: false,
                },
                {
                    name: 'a goal with no event names, which can match any event',
                    goals: [pinnedGoal('paused-flow', 'wuc_other', 30, null)],
                    flows: [],
                    eventName: 'wuc_other',
                    lookedUp: true,
                },
                {
                    name: 'nothing for a goal last live before the longest conversion window',
                    goals: [pinnedGoal('paused-flow', 'wuc_upgraded', 366 * 24 * 60)],
                    flows: [goalFlow(1)],
                    eventName: 'wuc_upgraded',
                    lookedUp: false,
                },
                {
                    name: 'nothing for an event no goal meets',
                    goals: [pinnedGoal('goal-flow-1', 'wuc_upgraded'), pinnedGoal('paused-flow', 'wuc_paid')],
                    flows: [goalFlow(1)],
                    eventName: 'wuc_other',
                    lookedUp: false,
                },
            ])('looks up watchers for $name', async ({ goals, flows, eventName, lookedUp }) => {
                const gated = await gatedMatcher(goals, flows)

                expect(await wake(gated, eventName)).toEqual(lookedUp ? lookedUpPairs : null)
            })

            it.each([
                { name: 'still within 2 minutes', at: 1, lookedUp: true },
                { name: 'past 2 minutes', at: 3, lookedUp: false },
            ])(
                'after a flow change, looks up every event of the team on reads that start $name of it',
                async ({ at, lookedUp }) => {
                    const gated = await gatedMatcher([pinnedGoal('goal-flow-1', 'wuc_upgraded')], [goalFlow(1)])

                    gated.pubSubHandlers['reload-hog-flows']({ teamId: 1 })
                    await (gated as any).refreshWatcherState()
                    expect(await wake(gated, 'wuc_other')).toEqual(lookedUpPairs)

                    const clock = jest.spyOn(Date, 'now').mockReturnValue(Date.now() + minutes(at))
                    try {
                        await (gated as any).refreshWatcherState()
                        expect(await wake(gated, 'wuc_other')).toEqual(lookedUp ? lookedUpPairs : null)
                    } finally {
                        clock.mockRestore()
                    }
                }
            )

            it('picks up new goals and drops a deleted flow on the next read', async () => {
                const kept = pinnedGoal('goal-flow-1', 'wuc_upgraded', 120)
                const gated = await gatedMatcher([kept, pinnedGoal('deleted-flow', 'wuc_paid', 120)], [goalFlow(1)])

                gated.goalRows = [kept, pinnedGoal('goal-flow-1', 'wuc_trial', 0)]
                await (gated as any).refreshWatcherState()

                expect(await wake(gated, 'wuc_trial')).toEqual(lookedUpPairs)
                expect(await wake(gated, 'wuc_paid')).toBeNull()
            })

            it.each([
                { name: 'never succeeded', firstReadFails: true, ageMinutes: 0, lookedUp: true },
                { name: 'failed for a few minutes', firstReadFails: false, ageMinutes: 3, lookedUp: false },
                { name: 'failed for longer than 5 minutes', firstReadFails: false, ageMinutes: 6, lookedUp: true },
            ])('when reading the goals $name', async ({ firstReadFails, ageMinutes, lookedUp }) => {
                const gated = new MatcherUnderTest({ CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PINNED_GOALS: 'on' })
                gated.goalRows = [pinnedGoal('goal-flow-1', 'wuc_upgraded')]
                gated.watcherRows = [
                    watcher({ function_id: 'paused-flow', oldest_created_at: new Date(flowEditedAt).toISOString() }),
                ]
                gated.setHogFlows({ 'goal-flow-1': goalFlow(1) })
                gated.failGoalsRead = firstReadFails
                await (gated as any).refreshWatcherState()
                gated.failGoalsRead = true

                const now = Date.now()
                const clock = jest.spyOn(Date, 'now').mockReturnValue(now + minutes(ageMinutes))
                try {
                    await (gated as any).refreshWatcherState()
                    expect(await wake(gated, 'wuc_other')).toEqual(lookedUp ? lookedUpPairs : null)
                } finally {
                    clock.mockRestore()
                }
            })

            it('looks up every event of a team with more goals than the cap', async () => {
                const goals = Array.from({ length: 501 }, (_, i) => pinnedGoal('goal-flow-1', `wuc_goal_${i}`))
                const gated = await gatedMatcher(goals, [goalFlow(1)])

                expect(await wake(gated, 'wuc_other')).toEqual(lookedUpPairs)
                expect((gated as any).pinnedGoalsByTeam.size).toBe(0)
            })

            it.each([
                { name: 'that times out', queued: false, readsAfter: 2 },
                { name: 'still waiting for a connection', queued: true, readsAfter: 1 },
            ])(
                'lets the tick finish on a goals read $name, with at most one read open',
                async ({ queued, readsAfter }) => {
                    jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate'] })
                    try {
                        const gated = new MatcherUnderTest({ CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PINNED_GOALS: 'shadow' })
                        gated.goalsReadGate = new Promise(() => {})
                        gated.goalsReadQueued = queued
                        const tick = (gated as any).refreshWatcherState()
                        const overlappingTick = (gated as any).refreshWatcherState()
                        const reads = (): number =>
                            gated.calls.filter((c) => c.sql.includes('workflows_hogflowconversiongoal')).length
                        expect(reads()).toBe(1)

                        await jest.advanceTimersByTimeAsync(20_000)
                        await Promise.all([tick, overlappingTick])
                        expect(gated.calls.some((c) => c.sql.includes('MIN(created_at)'))).toBe(true)

                        const nextTick = (gated as any).refreshWatcherState()
                        await jest.advanceTimersByTimeAsync(20_000)
                        await nextTick
                        expect(reads()).toBe(readsAfter)
                    } finally {
                        jest.useRealTimers()
                    }
                }
            )

            it('starts no second watcher scan while one is still running', async () => {
                const matcher = new MatcherUnderTest()
                let finishScan = (): void => {}
                matcher.watcherScanGate = new Promise((resolve) => (finishScan = resolve))
                const scans = (): number => matcher.calls.filter((c) => c.sql.includes('MIN(created_at)')).length

                const ticks = [(matcher as any).refreshWatcherState(), (matcher as any).refreshWatcherState()]
                await new Promise((resolve) => setImmediate(resolve))
                expect(scans()).toBe(1)

                finishScan()
                await Promise.all(ticks)
                expect(scans()).toBe(1)
            })

            it('counts a conversion and a would-be miss in shadow mode when the goals lack it', async () => {
                const missed = async (): Promise<number> =>
                    (await register.getSingleMetric('cdp_hogflow_matcher_filter_first_missed')!.get()).values.find(
                        (v) => v.labels.lookup === 'watcher_goals'
                    )?.value ?? 0
                const shadow = new MatcherUnderTest({ CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PINNED_GOALS: 'shadow' })
                shadow.goalRows = []
                shadow.watcherRows = [watcher({ oldest_created_at: new Date(flowEditedAt).toISOString() })]
                await (shadow as any).refreshWatcherState()
                const missedBefore = await missed()

                await shadow.runWake([cancelledEvent()])

                expect(shadow.queueAppMetricMock).toHaveBeenCalledWith(
                    expect.objectContaining({ metric_name: 'conversion', instance_id: 'flow-1' }),
                    'hog_flow'
                )
                expect((await missed()) - missedBefore).toBe(1)
            })
        })

        it.each([
            { goalEventBatch: 'first', counted: true },
            { goalEventBatch: 'second', counted: false },
        ])(
            'judges a held goal event by its own arrival when the goal expires between batches (goal event in the $goalEventBatch batch)',
            async ({ goalEventBatch, counted }) => {
                const firstArrival = Date.parse('2026-11-17T12:00:00Z')
                const coalescing = new MatcherUnderTest({
                    CDP_HOGFLOW_SUBSCRIPTION_MATCHER_EVENTS_COALESCE_MS: 60_000,
                    CONSUMER_MAX_BACKGROUND_TASKS: 2,
                })
                ;(coalescing as any).liveWatcherFlowsByTeam = new Map([[1, new Map([['flow-1', 0]])]])
                coalescing.watcherRows = [watcher({ expires_at: new Date(firstArrival + 200).toISOString() })]
                const handleBatch = (coalescing as any).eventsBatchHandler('test')
                const eventFor = (batch: string): any =>
                    rawEvent({ event: batch === goalEventBatch ? 'wuc_cancelled' : 'wuc_subscribed' })

                let clock = firstArrival
                const now = jest.spyOn(Date, 'now').mockImplementation(() => clock)
                try {
                    const first = await handleBatch([eventFor('first')])
                    clock = firstArrival + 400
                    const second = await handleBatch([eventFor('second')])
                    await Promise.all([first.backgroundTask, second.backgroundTask])
                } finally {
                    now.mockRestore()
                }

                const lookup = coalescing.calls.find((c) => c.sql.includes('FROM conversion_watchers'))
                expect(lookup?.params[4]).toEqual(new Date(firstArrival))
                expect(coalescing.calls.some((c) => c.sql.startsWith('DELETE FROM conversion_watchers'))).toBe(counted)
            }
        )

        it('counts a claimed watcher and emits the conversion event with its run id', async () => {
            matcher.watcherRows = [watcher()]

            await matcher.runWake([cancelledEvent()])

            expect(matcher.queueAppMetricMock).toHaveBeenCalledTimes(2)
            expect(matcher.queueAppMetricMock).toHaveBeenCalledWith(
                expect.objectContaining({
                    team_id: 1,
                    app_source_id: 'flow-1',
                    metric_name: 'conversion',
                    count: 1,
                    app_source_version: { id: 'flow-1', version: 1 },
                }),
                'hog_flow'
            )
            const byStart = matcher.queueAppMetricMock.mock.calls
                .map(([metric]) => metric)
                .find((metric) => metric.metric_name === 'conversion_by_start')
            expect(byStart).toMatchObject({
                team_id: 1,
                app_source_id: 'flow-1',
                instance_id: 'flow-1',
                count: 1,
                app_source_version: { id: 'flow-1', version: 1 },
            })
            expect(byStart.timestamp.toUTC().toISO()).toEqual('2026-11-01T09:15:00.000Z')
            expect(matcher.queueConversionEventMock).toHaveBeenCalledWith(
                expect.objectContaining({
                    event: '$workflows_conversion',
                    distinct_id: 'user-1',
                    properties: expect.objectContaining({
                        $workflow_id: 'flow-1',
                        $workflow_run_id: 'run-1',
                        $workflow_version: 1,
                        $workflow_conversion_type: 'event',
                    }),
                })
            )
        })

        it('counts only the watchers the delete actually claimed', async () => {
            matcher.watcherRows = [watcher(), watcher({ id: 'watcher-2', run_id: 'run-2' })]
            matcher.claimedWatcherIds = ['watcher-2']

            await matcher.runWake([cancelledEvent()])

            expect(matcher.queueAppMetricMock).toHaveBeenCalledTimes(2)
            expect(matcher.queueConversionEventMock).toHaveBeenCalledWith(
                expect.objectContaining({ properties: expect.objectContaining({ $workflow_run_id: 'run-2' }) })
            )
        })

        it('attributes a batch child conversion to its parent run', async () => {
            matcher.watcherRows = [watcher({ parent_run_id: 'batch-1' })]

            await matcher.runWake([cancelledEvent()])

            expect(matcher.queueAppMetricMock).toHaveBeenCalledWith(
                expect.objectContaining({ app_source_id: 'batch-1', metric_name: 'conversion' }),
                'hog_flow'
            )
            expect(matcher.queueAppMetricMock).toHaveBeenCalledWith(
                expect.objectContaining({ app_source_id: 'batch-1', metric_name: 'conversion_by_start' }),
                'hog_flow'
            )
        })

        it('counts a property goal from a person-property change', async () => {
            matcher.watcherRows = [
                watcher({
                    distinct_id: null,
                    person_id: 'person-uuid-1',
                    goal: { properties: personPropertyBytecode('plan', 'enterprise') },
                }),
            ]

            await matcher.runWake([
                makeGlobals({
                    event: { ...makeGlobals({}).event, event: '$person_updated', distinct_id: '' },
                    person: { id: 'person-uuid-1', properties: { plan: 'enterprise' }, name: '', url: '' },
                }),
            ])

            expect(matcher.queueAppMetricMock).toHaveBeenCalledTimes(2)
            expect(matcher.queueConversionEventMock).not.toHaveBeenCalled()
        })

        it('counts only event goals from a cohort membership change, and attributes them to the run', async () => {
            matcher.watcherRows = [
                watcher({
                    person_id: 'person-uuid-1',
                    goal: { events: [eventBytecode('$cohort_membership_changed')] },
                }),
                watcher({
                    id: 'watcher-2',
                    run_id: 'run-2',
                    person_id: 'person-uuid-1',
                    goal: { properties: ['_H', 1, 29] },
                }),
                watcher({
                    id: 'watcher-3',
                    run_id: 'run-3',
                    person_id: 'person-uuid-1',
                    goal: { events: [personEmailIsNotSetBytecode] },
                }),
            ]

            await matcher.runWake([cohortMembershipEvent()], 'cohort_membership')

            const claim = matcher.calls.find((c) => c.sql.startsWith('DELETE FROM conversion_watchers'))
            expect(claim?.params).toEqual([['watcher-1']])
            expect(matcher.queueConversionEventMock).toHaveBeenCalledWith(
                expect.objectContaining({
                    distinct_id: 'user-1',
                    properties: expect.objectContaining({ $workflow_run_id: 'run-1' }),
                })
            )
        })

        it('does not count a watcher whose goal does not match', async () => {
            matcher.watcherRows = [watcher()]

            await matcher.runWake([makeGlobals({})])

            expect(matcher.queueAppMetricMock).not.toHaveBeenCalled()
            expect(matcher.calls.find((c) => c.sql.startsWith('DELETE FROM conversion_watchers'))).toBeUndefined()
        })
    })

    describe('wake matrix: events / property / action combinations', () => {
        const ALWAYS_TRUE = ['_H', 1, 29]
        const PROPERTY_BYTECODE = ['_H', 1, 32, 'growth', 32, 'plan', 32, 'properties', 1, 2, 11]

        const eventEntry = { filters: { bytecode: eventBytecode('wakeup_event'), events: [{ id: 'wakeup_event' }] } }
        const actionEntry = {
            filters: { bytecode: eventBytecode('action_event'), events: [], actions: [{ id: 3, type: 'actions' }] },
        }
        const emptyEventEntry = { filters: { bytecode: ALWAYS_TRUE, events: [] } }
        const propertyCondition = {
            filters: {
                bytecode: PROPERTY_BYTECODE,
                properties: [{ key: 'plan', type: 'event', value: 'growth', operator: 'exact' }],
            },
        }
        const emptyCondition = { filters: { bytecode: ALWAYS_TRUE, properties: [] } }
        const eventShapedCondition = {
            filters: { bytecode: eventBytecode('special_event'), events: [{ id: 'special_event' }] },
        }

        const wakeWith = (event: string, properties: Record<string, any> = {}): HogFunctionInvocationGlobals =>
            makeGlobals({ event: { ...makeGlobals({}).event, event, properties } })
        const matchingEvent = (): HogFunctionInvocationGlobals => wakeWith('wakeup_event')
        const actionEvent = (): HogFunctionInvocationGlobals => wakeWith('action_event')
        const propertyEvent = (): HogFunctionInvocationGlobals => wakeWith('some_event', { plan: 'growth' })
        const unrelatedEvent = (): HogFunctionInvocationGlobals => wakeWith('unrelated_event', { plan: 'starter' })

        interface WakeCase {
            name: string
            config: Record<string, any>
            event: () => HogFunctionInvocationGlobals
            source?: string
            woken: boolean
        }

        const cases: WakeCase[] = [
            {
                name: 'event only + matching event',
                config: { events: [eventEntry] },
                event: matchingEvent,
                woken: true,
            },
            {
                name: 'property only + satisfying event',
                config: { condition: propertyCondition },
                event: propertyEvent,
                woken: true,
            },
            {
                name: 'event + property + matching event',
                config: { events: [eventEntry], condition: propertyCondition },
                event: matchingEvent,
                woken: true,
            },
            {
                name: 'event + property + satisfying event',
                config: { events: [eventEntry], condition: propertyCondition },
                event: propertyEvent,
                woken: true,
            },
            {
                name: 'action only + action event',
                config: { events: [actionEntry] },
                event: actionEvent,
                woken: true,
            },
            {
                name: 'action + property + action event',
                config: { events: [actionEntry], condition: propertyCondition },
                event: actionEvent,
                woken: true,
            },
            {
                name: 'action + property + satisfying event',
                config: { events: [actionEntry], condition: propertyCondition },
                event: propertyEvent,
                woken: true,
            },
            {
                name: 'event + empty property (suppressed) + matching event',
                config: { events: [eventEntry], condition: emptyCondition },
                event: matchingEvent,
                woken: true,
            },
            {
                name: 'empty events (suppressed) + property + satisfying event',
                config: { events: [emptyEventEntry], condition: propertyCondition },
                event: propertyEvent,
                woken: true,
            },
            {
                name: 'condition via events shape (no properties) + matching event',
                config: { condition: eventShapedCondition },
                event: () => wakeWith('special_event'),
                woken: true,
            },
            {
                name: 'event only + unrelated event',
                config: { events: [eventEntry] },
                event: unrelatedEvent,
                woken: false,
            },
            {
                name: 'property only + unrelated event',
                config: { condition: propertyCondition },
                event: unrelatedEvent,
                woken: false,
            },
            {
                name: 'event + property + unrelated event',
                config: { events: [eventEntry], condition: propertyCondition },
                event: unrelatedEvent,
                woken: false,
            },
            {
                name: 'empty property only + unrelated event',
                config: { condition: emptyCondition },
                event: unrelatedEvent,
                woken: false,
            },
            {
                name: 'empty events only + unrelated event',
                config: { events: [emptyEventEntry] },
                event: unrelatedEvent,
                woken: false,
            },
            {
                name: 'empty events + empty property + unrelated event',
                config: { events: [emptyEventEntry], condition: emptyCondition },
                event: unrelatedEvent,
                woken: false,
            },
            {
                name: 'cohort join entry + cohort membership change',
                config: {
                    events: [
                        {
                            filters: {
                                bytecode: eventBytecode('$cohort_membership_changed'),
                                events: [{ id: '$cohort_membership_changed' }],
                            },
                        },
                    ],
                },
                event: cohortMembershipEvent,
                source: 'cohort_membership',
                woken: true,
            },
            {
                name: 'person property condition + cohort membership change',
                config: {
                    condition: {
                        filters: {
                            bytecode: ALWAYS_TRUE,
                            properties: [{ key: 'email', type: 'person', operator: 'is_not_set' }],
                        },
                    },
                },
                event: cohortMembershipEvent,
                source: 'cohort_membership',
                woken: false,
            },
            {
                name: 'event entry that reads the person + cohort membership change',
                config: {
                    events: [
                        {
                            filters: {
                                bytecode: personEmailIsNotSetBytecode,
                                events: [{ id: '$cohort_membership_changed' }],
                            },
                        },
                    ],
                },
                event: cohortMembershipEvent,
                source: 'cohort_membership',
                woken: false,
            },
        ]

        it('after a wait-condition edit, only the new condition wakes a parked job', async () => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: null,
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({
                'flow-1': makeHogFlow({
                    id: 'flow-1',
                    actions: [
                        {
                            id: 'trigger_node',
                            name: 'Trigger',
                            type: 'trigger',
                            config: { type: 'event', filters: {} },
                        },
                        {
                            id: 'wait_node',
                            name: 'Wait',
                            type: 'wait_until_condition',
                            config: {
                                max_wait_duration: '5m',
                                events: [
                                    {
                                        filters: {
                                            bytecode: eventBytecode('new_wake_event'),
                                            events: [{ id: 'new_wake_event' }],
                                        },
                                    },
                                ],
                            },
                        },
                        { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                    ],
                } as any),
            })

            await matcher.runWake([wakeWith('old_wake_event')])
            expect(matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))).toBeUndefined()

            matcher.calls = []
            await matcher.runWake([wakeWith('new_wake_event')])
            expect(matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))).toBeDefined()
        })

        it.each(cases)('$name -> woken: $woken', async ({ config, event, source, woken }) => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: 'user-1',
                    person_id: 'person-uuid-1',
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({
                'flow-1': makeHogFlow({
                    id: 'flow-1',
                    actions: [
                        {
                            id: 'trigger_node',
                            name: 'Trigger',
                            type: 'trigger',
                            config: { type: 'event', filters: {} },
                        },
                        {
                            id: 'wait_node',
                            name: 'Wait',
                            type: 'wait_until_condition',
                            config: { max_wait_duration: '5m', ...config },
                        },
                        { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                    ],
                } as any),
            })

            await matcher.runWake([event()], source)

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            if (woken) {
                expect(update).toBeDefined()
            } else {
                expect(update).toBeUndefined()
            }
        })
    })

    describe('person wakes the matcher cannot decide', () => {
        const READS_EVENT_FILTERS = {
            bytecode: ['_H', 1, 32, 'growth', 32, 'plan', 32, 'properties', 1, 2, 11],
            properties: [{ key: 'plan', type: 'event', value: 'growth', operator: 'exact' }],
        }
        const READS_PERSON_FILTERS = {
            bytecode: personPropertyBytecode('plan', 'growth'),
            properties: [{ key: 'plan', type: 'person', value: 'growth', operator: 'exact' }],
        }
        const READS_EVENT_AND_PERSON_FILTERS = {
            bytecode: READS_EVENT_FILTERS.bytecode,
            properties: [...READS_EVENT_FILTERS.properties, ...READS_PERSON_FILTERS.properties],
        }
        const READS_VARIABLE_FILTERS = {
            bytecode: ['_H', 1, 32, 'gold', 32, 'tier', 32, 'variables', 1, 2, 11],
            properties: [{ key: 'tier', type: 'workflow_variable', value: 'gold', operator: 'exact' }],
        }

        const parkOn = (filters: Record<string, any>): void => {
            matcher.findRows = [
                {
                    id: 'job-1',
                    team_id: 1,
                    function_id: 'flow-1',
                    action_id: 'wait_node',
                    distinct_id: null,
                    person_id: 'person-uuid-1',
                },
            ]
            matcher.wakeRows = [{ ...matcher.findRows[0], state: stateBuffer({ currentAction: { id: 'wait_node' } }) }]
            matcher.updateRowCount = 1
            matcher.setHogFlows({
                'flow-1': makeHogFlow({
                    id: 'flow-1',
                    actions: [
                        {
                            id: 'trigger_node',
                            name: 'Trigger',
                            type: 'trigger',
                            config: { type: 'event', filters: {} },
                        },
                        {
                            id: 'wait_node',
                            name: 'Wait',
                            type: 'wait_until_condition',
                            config: { max_wait_duration: '5m', condition: { filters } },
                        },
                        { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                    ],
                } as any),
            })
        }

        const personWake = (): HogFunctionInvocationGlobals =>
            makeGlobals({
                event: { ...makeGlobals({}).event, event: '$person_updated', distinct_id: '', properties: {} },
                person: { id: 'person-uuid-1', properties: { plan: 'growth' }, name: '', url: '' },
            })

        it('wakes a wait whose condition reads the person and the event, and leaves the decision to the worker', async () => {
            parkOn(READS_EVENT_AND_PERSON_FILTERS)

            await matcher.runWake([personWake()], 'person')

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeDefined()
            const written = parseJSON(update!.params[1][0].toString('utf-8'))
            expect(written.state.currentAction.recheckWake).toBe(true)
            expect(written.state.currentAction.eventMatched).toBeUndefined()
        })

        it('wakes a wait whose condition selects an event and reads the person', async () => {
            parkOn({
                ...READS_PERSON_FILTERS,
                events: [{ id: 'signed_up', name: 'signed_up', type: 'events', order: 0 }],
            })

            await matcher.runWake([personWake()], 'person')

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeDefined()
            const written = parseJSON(update!.params[1][0].toString('utf-8'))
            expect(written.state.currentAction.recheckWake).toBe(true)
        })

        it('still decides a person-only condition itself', async () => {
            parkOn(READS_PERSON_FILTERS)

            await matcher.runWake([personWake()], 'person')

            const update = matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))
            expect(update).toBeDefined()
            const written = parseJSON(update!.params[1][0].toString('utf-8'))
            expect(written.state.currentAction.eventMatched).toBe(true)
            expect(written.state.currentAction.recheckWake).toBeUndefined()
        })

        it.each([
            ['the event', READS_EVENT_FILTERS],
            ['a workflow variable', READS_VARIABLE_FILTERS],
            ['an action', { bytecode: READS_EVENT_FILTERS.bytecode, actions: [{ id: 7, type: 'actions', order: 0 }] }],
        ])('does not wake a wait whose condition reads only %s on a person change', async (_, filters) => {
            parkOn(filters)

            await matcher.runWake([personWake()], 'person')

            expect(matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))).toBeUndefined()
        })

        it('does not wake on the events stream, where the real event is present', async () => {
            parkOn(READS_EVENT_FILTERS)

            await matcher.runWake([
                makeGlobals({ event: { ...makeGlobals({}).event, properties: { plan: 'starter' } } }),
            ])

            expect(matcher.calls.find((c) => c.sql.startsWith('UPDATE cyclotron_jobs'))).toBeUndefined()
        })
    })

    describe('step resumes', () => {
        const jobId = 'b1f0c2d4-0000-4000-8000-000000000001'
        const originKey = `${jobId}:task_node:3`
        const rawResume = (properties: Record<string, any>, team_id = 2): any => ({
            value: Buffer.from(
                JSON.stringify({
                    team_id,
                    event: {
                        uuid: 'evt-uuid-resume',
                        event: '$workflow_step_resume',
                        distinct_id: `team_${team_id}`,
                        properties,
                        timestamp: '2024-01-01T00:00:00Z',
                    },
                })
            ),
        })
        const parkedState = (key = originKey): Buffer =>
            stateBuffer({
                actionStepCount: 3,
                currentAction: {
                    id: 'task_node',
                    startedAtTimestamp: 1,
                    awaitingResume: { key, deadlineAt: 'x', dispatch: {} },
                },
            })
        const resume = { origin_key: originKey, status: 'completed', result: { final_message: 'done' } }
        const resumeUpdate = () =>
            matcher.calls.find(
                (c) => c.sql.startsWith('UPDATE cyclotron_jobs') && c.sql.includes('SET scheduled = NOW(), state')
            )
        const writtenState = (): any => parseJSON(resumeUpdate()!.params[1][0].toString('utf-8'))

        it('routes a resume out of the events stream even for a team with no wait steps', () => {
            const other = { value: Buffer.from(JSON.stringify({ team_id: 2, event: { event: 'other' } })) }

            const { resumes, rest } = matcher._splitStepResumes([rawResume(resume), other])

            expect(resumes).toEqual([{ ...resume, jobId, actionId: 'task_node' }])
            expect(rest).toEqual([other])
        })

        it.each([
            'nope',
            'not-a-uuid:task:3',
            `${jobId}::3`,
            `${jobId}:task:-1`,
            `${jobId}:task:3.r0`,
            `${jobId}:task:NaN`,
        ])('drops an invalid key: %s', (origin_key) => {
            const { resumes, rest } = matcher._splitStepResumes([rawResume({ ...resume, origin_key })])

            expect(resumes).toEqual([])
            expect(rest).toEqual([])
        })

        it('wakes a parked job and stamps the result on its step', async () => {
            matcher.resumeRows = [{ id: jobId, status: 'available', state: parkedState() }]

            await matcher.processStepResumes([{ ...resume, status: 'completed', jobId, actionId: 'task_node' }])

            expect(resumeUpdate()!.params[0]).toEqual([jobId])
            expect(writtenState().state.currentAction.resumeResult).toEqual({
                key: originKey,
                status: 'completed',
                result: { final_message: 'done' },
            })
        })

        it.each([
            ['the job is still running', 'running', parkedState()],
            ['the job already finished', 'completed', parkedState()],
            ['the job failed', 'failed', parkedState()],
            ['the wake belongs to an earlier visit', 'available', parkedState(`${jobId}:task_node:2`)],
        ])('wakes nothing when %s', async (_, status, state) => {
            matcher.resumeRows = [{ id: jobId, status, state }]

            await matcher.processStepResumes([{ ...resume, status: 'completed', jobId, actionId: 'task_node' }])

            expect(resumeUpdate()).toBeUndefined()
        })

        it('applies the current wake when a stale one shares the batch', async () => {
            matcher.resumeRows = [{ id: jobId, status: 'available', state: parkedState() }]
            const parsedResume = { ...resume, status: 'completed' as const, jobId, actionId: 'task_node' }

            await matcher.processStepResumes([
                { ...parsedResume, origin_key: `${jobId}:task_node:2`, status: 'failed' },
                parsedResume,
            ])

            expect(writtenState().state.currentAction.resumeResult.key).toBe(originKey)
        })
    })
})
