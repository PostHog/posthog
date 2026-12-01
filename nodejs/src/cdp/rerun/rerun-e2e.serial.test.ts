import { MockKafkaProducerWrapper } from '~/tests/helpers/mocks/producer.mock'
import { mockFetch } from '~/tests/helpers/mocks/request.mock'

import { KafkaProducerObserver } from '~/tests/helpers/mocks/producer.spy'

import { DateTime } from 'luxon'
import { Pool } from 'pg'

import { KAFKA_HOG_INVOCATION_RESULTS } from '~/common/config/kafka-topics'
import { KafkaProducerWrapper } from '~/common/kafka/producer'
import { PersonReadRepository } from '~/common/persons/repositories/person-repository'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { Clickhouse } from '~/tests/helpers/clickhouse'
import { waitForExpect } from '~/tests/helpers/expectations'
import { waitForHogInvocationResultsMvReady } from '~/tests/helpers/hog-invocation-results'
import { TEST_KAFKA_TOPICS, ensureKafkaTopics } from '~/tests/helpers/kafka'
import { getFirstTeam, resetTestDatabase } from '~/tests/helpers/sql'

import { Hub, Team } from '../../types'
import { FixtureHogFlowBuilder } from '../_tests/builders/hogflow.builder'
import { HOG_FILTERS_EXAMPLES, HOG_INPUTS_EXAMPLES } from '../_tests/examples'
import {
    insertHogFunction as _insertHogFunction,
    createHogExecutionGlobals,
    insertHogFunctionTemplate,
} from '../_tests/fixtures'
import { insertHogFlow } from '../_tests/fixtures-hogflows'
import { CdpConsumerBaseDeps } from '../consumers/cdp-base.consumer'
import { CdpCyclotronWorkerHogFlow } from '../consumers/cdp-cyclotron-worker-hogflow.consumer'
import { CdpCyclotronWorker } from '../consumers/cdp-cyclotron-worker.consumer'
import { CdpEventsConsumer } from '../consumers/cdp-events.consumer'
import { CdpRerunWorkerConsumer } from '../consumers/cdp-rerun-worker.consumer'
import { CyclotronJobQueueKafka } from '../services/job-queue/job-queue-kafka'
import { CyclotronJobQueuePostgresV2 } from '../services/job-queue/job-queue-postgres-v2'
import { compileHog } from '../templates/compiler'
import { HogFunctionInvocationGlobals, HogFunctionType } from '../types'
import { RerunJobManager } from './rerun-job.manager'
import { RERUN_QUEUE_NAME } from './rerun-job.types'

const ActualKafkaProducerWrapper = jest.requireActual('~/common/kafka/producer').KafkaProducerWrapper

const NODE_DB_URL = 'postgres://posthog:posthog@localhost:5432/test_cyclotron_node'

interface PersistedRow {
    invocation_id: string
    status: string
    is_retry: number
    attempts: number
    error_kind: string
    function_kind: string
    invocation_globals: string
}

describe('CDP hog invocation rerun e2e', () => {
    jest.setTimeout(60_000)

    let hub: Hub
    let kafkaProducer: KafkaProducerWrapper
    let team: Team
    let fnFetch: HogFunctionType
    let globals: HogFunctionInvocationGlobals
    let mockProducerObserver: KafkaProducerObserver
    let eventsConsumer: CdpEventsConsumer
    let cyclotronWorker: CdpCyclotronWorker
    let hogflowWorker: CdpCyclotronWorkerHogFlow
    let rerunManager: RerunJobManager
    let rerunWorker: CdpRerunWorkerConsumer
    let kafkaQueue: CyclotronJobQueueKafka
    let postgresV2Queue: CyclotronJobQueuePostgresV2
    let nodeAssertPool: Pool
    let clickhouse: Clickhouse
    let cdpDeps: CdpConsumerBaseDeps

    beforeAll(() => {
        clickhouse = Clickhouse.create()
    })

    afterAll(() => {
        clickhouse?.close()
        jest.useRealTimers()
    })

    beforeEach(async () => {
        MockKafkaProducerWrapper.create = jest.fn((...args: any[]) => ActualKafkaProducerWrapper.create(...args))

        await ensureKafkaTopics([...TEST_KAFKA_TOPICS, KAFKA_HOG_INVOCATION_RESULTS])
        await clickhouse.truncate('hog_invocation_results_data')
        await waitForHogInvocationResultsMvReady(clickhouse)
        await resetTestDatabase()
        await clickhouse.truncate('hog_invocation_results_data')

        hub = await createHub()
        kafkaProducer = await ActualKafkaProducerWrapper.create(hub.KAFKA_CLIENT_RACK)
        mockProducerObserver = new KafkaProducerObserver(kafkaProducer)

        team = await getFirstTeam(hub.postgres)

        const mockPersonRepo: jest.Mocked<PersonReadRepository> = {
            fetchPerson: jest.fn().mockResolvedValue(undefined),
            fetchPersonsByDistinctIds: jest.fn().mockResolvedValue([
                {
                    id: '1',
                    uuid: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7e1',
                    team_id: team.id,
                    properties: { email: 'rerun-e2e@posthog.com' },
                    created_at: DateTime.utc(),
                    version: 1,
                    is_identified: true,
                    is_user_id: null,
                    last_seen_at: null,
                    distinct_id: 'distinct_id',
                },
            ]),
            fetchPersonsByPersonIds: jest.fn().mockResolvedValue([]),
            fetchDistinctIdsForPersons: jest.fn().mockResolvedValue({}),
        }

        mockProducerObserver.resetKafkaProducer()

        hub.CDP_FETCH_RETRIES = 0
        hub.CDP_FETCH_BACKOFF_BASE_MS = 1
        hub.CDP_CYCLOTRON_COMPRESS_KAFKA_DATA = true
        hub.CYCLOTRON_NODE_DATABASE_URL = NODE_DB_URL
        hub.HOG_INVOCATION_RESULTS_ENABLED = true

        nodeAssertPool = new Pool({ connectionString: NODE_DB_URL })
        await nodeAssertPool.query('DELETE FROM cyclotron_jobs WHERE queue_name = $1', [RERUN_QUEUE_NAME])

        const hog = `
        let res := fetch(inputs.url, {
            'headers': { 'Content-Type': 'application/json' },
            'body': inputs.body,
            'method': inputs.method
        });
        print('Fetch response:', res);
        `

        fnFetch = await _insertHogFunction(hub.postgres, team.id, {
            type: 'destination',
            hog,
            bytecode: await compileHog(hog),
            inputs_schema: HOG_INPUTS_EXAMPLES.simple_fetch.inputs_schema ?? [],
            inputs: HOG_INPUTS_EXAMPLES.simple_fetch.inputs,
            ...HOG_FILTERS_EXAMPLES.no_filters,
        })

        kafkaQueue = new CyclotronJobQueueKafka(hub.KAFKA_CLIENT_RACK, hub, hub.CONSUMER_BATCH_SIZE)
        postgresV2Queue = new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)

        cdpDeps = { ...createCdpConsumerDeps(hub, kafkaProducer), personRepository: mockPersonRepo }

        eventsConsumer = new CdpEventsConsumer(hub, cdpDeps, {
            hogQueue: kafkaQueue,
            hogflowQueue: postgresV2Queue,
        })
        eventsConsumer['kafkaConsumer'] = {
            connect: jest.fn(),
            disconnect: jest.fn(),
            isHealthy: jest.fn(),
        } as any
        await eventsConsumer.start()

        cyclotronWorker = new CdpCyclotronWorker(hub, cdpDeps, kafkaQueue)
        await cyclotronWorker.start()

        rerunManager = new RerunJobManager({ dbUrl: NODE_DB_URL, maxCount: 10000 })
        await rerunManager.connect()

        globals = createHogExecutionGlobals({
            project: { id: team.id } as any,
            event: {
                uuid: '0d0ff14e-1b15-4afe-99e3-1ea83f0e3aab',
                event: '$pageview',
                properties: { $current_url: 'https://posthog.com' },
                timestamp: '2026-05-10T09:00:00Z',
            } as any,
        })
    })

    afterEach(async () => {
        await Promise.all([
            eventsConsumer?.stop().catch(() => undefined),
            cyclotronWorker?.stop().catch(() => undefined),
            hogflowWorker?.stop().catch(() => undefined),
            rerunWorker?.stop().catch(() => undefined),
            rerunManager?.disconnect().catch(() => undefined),
        ])
        await kafkaProducer?.disconnect()
        await closeHub(hub)
        await nodeAssertPool.end()
        mockProducerObserver?.resetKafkaProducer()
    })

    it('produces a succeeded lifecycle row, then reruns the invocation via the wrapper-job pipeline', async () => {
        mockFetch.mockResolvedValue({
            status: 200,
            json: () => Promise.resolve({ ok: true }),
            text: () => Promise.resolve('{"ok":true}'),
            headers: { 'Content-Type': 'application/json' },
            dump: () => Promise.resolve(),
        })

        const { invocations } = await eventsConsumer.processBatch([globals])
        expect(invocations).toHaveLength(1)

        await waitForExpect(async () => {
            const rows = await clickhouse.query<PersistedRow>(
                `SELECT invocation_id, status, is_retry, attempts, error_kind, function_kind
                 FROM hog_invocation_results
                 WHERE team_id = ${team.id} AND function_id = '${fnFetch.id}' AND status = 'succeeded'`
            )
            expect(rows.length).toBeGreaterThanOrEqual(1)
        }, 30_000)

        const originalRows = await clickhouse.query<PersistedRow>(
            `SELECT invocation_id, status, is_retry, attempts, error_kind, function_kind, invocation_globals
             FROM hog_invocation_results
             WHERE team_id = ${team.id} AND function_id = '${fnFetch.id}' AND status = 'succeeded'`
        )
        const originalInvocationId = originalRows[0].invocation_id
        expect(originalRows[0].is_retry).toBe(0)
        expect(originalRows[0].function_kind).toBe('hog_function')
        expect(originalRows[0].invocation_globals.length).toBeGreaterThan(0)
        expect(originalRows[0].invocation_globals.startsWith('{')).toBe(false)

        const windowStart = new Date(Date.now() - 7 * 24 * 60 * 60 * 1000).toISOString()
        const windowEnd = new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString()
        const rerunJobId = await rerunManager.enqueue(team.id, 'hog_function', fnFetch.id, {
            filter: {
                window_start: windowStart,
                window_end: windowEnd,
                status: ['succeeded'],
                invocation_ids: [originalInvocationId],
            },
        })

        const wrapperRow = await nodeAssertPool.query(
            'SELECT id, queue_name, status FROM cyclotron_jobs WHERE id = $1',
            [rerunJobId]
        )
        expect(wrapperRow.rows[0]).toMatchObject({
            id: rerunJobId,
            queue_name: RERUN_QUEUE_NAME,
            status: 'available',
        })

        rerunWorker = new CdpRerunWorkerConsumer(
            { ...hub, CDP_CYCLOTRON_JOB_QUEUE_CONSUMER_MODE: 'postgres' },
            cdpDeps,
            { hog_function: kafkaQueue, hog_flow: postgresV2Queue }
        )
        await rerunWorker.start()

        await waitForExpect(async () => {
            const res = await nodeAssertPool.query('SELECT status FROM cyclotron_jobs WHERE id = $1', [rerunJobId])
            expect(res.rows[0]?.status).toBe('completed')
        }, 30_000)

        await waitForExpect(async () => {
            const rows = await clickhouse.query<PersistedRow>(
                `SELECT invocation_id, status, is_retry, attempts, error_kind, function_kind
                 FROM hog_invocation_results
                 WHERE team_id = ${team.id}
                   AND function_id = '${fnFetch.id}'
                   AND invocation_id = '${originalInvocationId}'
                   AND is_retry = 1`
            )
            expect(rows.length).toBeGreaterThanOrEqual(1)
            for (const row of rows) {
                expect(row.attempts).toBe(1)
            }
        }, 30_000)

        await waitForExpect(() => {
            expect(mockFetch.mock.calls.length).toBeGreaterThanOrEqual(2)
        }, 30_000)
    })

    it('reruns successfully when person rehydration misses and the input reads person.properties', async () => {
        const FALLBACK_WEBHOOK_URL = 'https://example.com/person-props-fallback'
        const gclidLikeHog = `
        let res := fetch(inputs.url, { 'method': 'POST', 'body': f'foo={inputs.foo}' });
        print('Fetch response:', res);
        `
        const personPropsFn = await _insertHogFunction(hub.postgres, team.id, {
            type: 'destination',
            hog: gclidLikeHog,
            bytecode: await compileHog(gclidLikeHog),
            inputs_schema: [
                { key: 'url', type: 'string', label: 'URL', secret: false, required: true },
                { key: 'foo', type: 'string', label: 'foo', secret: false, required: false },
            ],
            inputs: {
                url: {
                    value: FALLBACK_WEBHOOK_URL,
                    bytecode: ['_h', 32, FALLBACK_WEBHOOK_URL],
                },
                foo: {
                    value: '{person.properties.foo ?? event.properties.foo}',
                    bytecode: await compileHog('return person.properties.foo ?? event.properties.foo'),
                },
            },
            ...HOG_FILTERS_EXAMPLES.no_filters,
        })

        mockFetch.mockResolvedValue({
            status: 200,
            json: () => Promise.resolve({ ok: true }),
            text: () => Promise.resolve('{"ok":true}'),
            headers: { 'Content-Type': 'application/json' },
            dump: () => Promise.resolve(),
        })

        const personRepo = cdpDeps.personRepository as jest.Mocked<PersonReadRepository>
        personRepo.fetchPersonsByDistinctIds.mockResolvedValue([])

        const cookielessGlobals = createHogExecutionGlobals({
            project: { id: team.id } as any,
            event: {
                uuid: 'aaaa1111-bbbb-2222-cccc-333333333333',
                event: '$pageview',
                distinct_id: 'cookieless_stub',
                properties: { foo: 'from-event' },
                timestamp: '2026-07-02T09:00:00Z',
            } as any,
            person: {
                id: '',
                name: 'cookieless_stub',
                url: 'http://localhost:8000/persons/cookieless_stub',
                properties: {},
            },
        })

        const { invocations } = await eventsConsumer.processBatch([cookielessGlobals])
        const personPropsInvocations = invocations.filter((i) => i.functionId === personPropsFn.id)
        expect(personPropsInvocations).toHaveLength(1)

        await waitForExpect(async () => {
            const rows = await clickhouse.query<PersistedRow>(
                `SELECT invocation_id, status FROM hog_invocation_results
                 WHERE team_id = ${team.id} AND function_id = '${personPropsFn.id}' AND status = 'succeeded'`
            )
            expect(rows.length).toBeGreaterThanOrEqual(1)
        }, 30_000)

        const originalRows = await clickhouse.query<PersistedRow>(
            `SELECT invocation_id, status FROM hog_invocation_results
             WHERE team_id = ${team.id} AND function_id = '${personPropsFn.id}' AND status = 'succeeded'`
        )
        const originalInvocationId = originalRows[0].invocation_id

        const windowStart = new Date(Date.now() - 7 * 24 * 60 * 60 * 1000).toISOString()
        const windowEnd = new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString()
        const rerunJobId = await rerunManager.enqueue(team.id, 'hog_function', personPropsFn.id, {
            filter: {
                window_start: windowStart,
                window_end: windowEnd,
                status: ['succeeded'],
                invocation_ids: [originalInvocationId],
            },
        })

        rerunWorker = new CdpRerunWorkerConsumer(
            { ...hub, CDP_CYCLOTRON_JOB_QUEUE_CONSUMER_MODE: 'postgres' },
            cdpDeps,
            { hog_function: kafkaQueue, hog_flow: postgresV2Queue }
        )
        await rerunWorker.start()

        await waitForExpect(async () => {
            const res = await nodeAssertPool.query('SELECT status FROM cyclotron_jobs WHERE id = $1', [rerunJobId])
            expect(res.rows[0]?.status).toBe('completed')
        }, 30_000)

        await waitForExpect(() => {
            expect(
                mockFetch.mock.calls.filter(([url]) => String(url).startsWith(FALLBACK_WEBHOOK_URL)).length
            ).toBeGreaterThanOrEqual(2)
        }, 30_000)
        const ourCalls = mockFetch.mock.calls.filter(([url]) => String(url).startsWith(FALLBACK_WEBHOOK_URL))
        const rerunBody = String((ourCalls[ourCalls.length - 1] as any)[1]?.body ?? '')
        expect(rerunBody).toContain('foo=from-event')
    })

    it('reruns a multi-action hog flow by resuming, not restarting, so completed actions do not re-fire', async () => {
        const FLOW_WEBHOOK_URL = 'https://example.com/flow-resume-webhook'

        mockFetch.mockResolvedValue({
            status: 200,
            json: () => Promise.resolve({ ok: true }),
            text: () => Promise.resolve('{"ok":true}'),
            headers: { 'Content-Type': 'application/json' },
            dump: () => Promise.resolve(),
        })

        await insertHogFunctionTemplate(hub.postgres, {
            id: 'template-rerun-e2e-fetch',
            name: 'Rerun E2E Fetch',
            code: `
            let res := fetch(inputs.url, {'method': inputs.method});
            print('Fetch result:', res.status);
            `,
            inputs_schema: [
                { key: 'url', type: 'string', required: true },
                { key: 'method', type: 'string', required: false },
            ],
        })

        const flow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    function_1: {
                        type: 'function',
                        config: {
                            template_id: 'template-rerun-e2e-fetch',
                            inputs: { url: { value: FLOW_WEBHOOK_URL }, method: { value: 'POST' } },
                        },
                    },
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, flow)

        hogflowWorker = new CdpCyclotronWorkerHogFlow(hub, cdpDeps, postgresV2Queue)
        await hogflowWorker.start()

        const { backgroundTask } = await eventsConsumer.processBatch([globals])
        await backgroundTask

        await waitForExpect(() => {
            expect(mockFetch.mock.calls.filter(([url]) => String(url) === FLOW_WEBHOOK_URL).length).toBe(1)
        }, 15_000)

        await waitForExpect(async () => {
            const rows = await clickhouse.query<PersistedRow>(
                `SELECT invocation_id, status, is_retry, function_kind
                 FROM hog_invocation_results
                 WHERE team_id = ${team.id} AND function_id = '${flow.id}' AND status = 'succeeded'`
            )
            expect(rows.length).toBeGreaterThanOrEqual(1)
        }, 30_000)

        const originalRows = await clickhouse.query<PersistedRow>(
            `SELECT invocation_id, status, is_retry, function_kind
             FROM hog_invocation_results
             WHERE team_id = ${team.id} AND function_id = '${flow.id}' AND status = 'succeeded'`
        )
        expect(originalRows[0].function_kind).toBe('hog_flow')
        expect(originalRows[0].is_retry).toBe(0)
        const originalInvocationId = originalRows[0].invocation_id

        const windowStart = new Date(Date.now() - 7 * 24 * 60 * 60 * 1000).toISOString()
        const windowEnd = new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString()
        const rerunJobId = await rerunManager.enqueue(team.id, 'hog_flow', flow.id, {
            filter: {
                window_start: windowStart,
                window_end: windowEnd,
                status: ['succeeded'],
                invocation_ids: [originalInvocationId],
            },
        })

        rerunWorker = new CdpRerunWorkerConsumer(
            { ...hub, CDP_CYCLOTRON_JOB_QUEUE_CONSUMER_MODE: 'postgres' },
            cdpDeps,
            { hog_function: kafkaQueue, hog_flow: postgresV2Queue }
        )
        await rerunWorker.start()

        await waitForExpect(async () => {
            const res = await nodeAssertPool.query('SELECT status FROM cyclotron_jobs WHERE id = $1', [rerunJobId])
            expect(res.rows[0]?.status).toBe('completed')
        }, 30_000)

        await waitForExpect(async () => {
            const rows = await clickhouse.query<PersistedRow>(
                `SELECT invocation_id, status, is_retry, function_kind
                 FROM hog_invocation_results
                 WHERE team_id = ${team.id}
                   AND function_id = '${flow.id}'
                   AND invocation_id = '${originalInvocationId}'
                   AND is_retry = 1`
            )
            expect(rows.length).toBeGreaterThanOrEqual(1)
        }, 30_000)

        expect(mockFetch.mock.calls.filter(([url]) => String(url) === FLOW_WEBHOOK_URL).length).toBe(1)
    })
})
