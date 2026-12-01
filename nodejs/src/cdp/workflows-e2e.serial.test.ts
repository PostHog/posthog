import { MockKafkaProducerWrapper } from '~/tests/helpers/mocks/producer.mock'
import { mockFetch, mockInternalFetch } from '~/tests/helpers/mocks/request.mock'

import { KafkaProducerObserver } from '~/tests/helpers/mocks/producer.spy'

import jsonwebtoken from 'jsonwebtoken'
import { DateTime } from 'luxon'
import { Pool } from 'pg'
import { register } from 'prom-client'
import supertest from 'supertest'
import express from 'ultimate-express'

import { HogFlow } from '~/cdp/schema/hogflow'
import { template as createTaskTemplate } from '~/cdp/templates/_destinations/posthog_tasks/posthog-create-task.template'
import { template as webhookTemplate } from '~/cdp/templates/_destinations/webhook/webhook.template'
import { setupExpressApp } from '~/common/api/router'
import {
    KAFKA_APP_METRICS_2,
    KAFKA_HOG_INVOCATION_RESULTS,
    KAFKA_LOG_ENTRIES,
    KAFKA_MESSAGE_ASSETS,
} from '~/common/config/kafka-topics'
import { KafkaProducerWrapper } from '~/common/kafka/producer'
import { InternalPersonWithDistinctId, PersonReadRepository } from '~/common/persons/repositories/person-repository'
import { deleteKeysWithPrefix } from '~/common/redis/_tests/redis'
import { InternalFetchService } from '~/common/services/internal-fetch'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { FetchResponse } from '~/common/utils/request'
import { UUIDT } from '~/common/utils/utils'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { waitForExpect } from '~/tests/helpers/expectations'
import { TEST_KAFKA_TOPICS, ensureKafkaTopics } from '~/tests/helpers/kafka'
import { setTeamQuotaLimited } from '~/tests/helpers/quota-limits'
import { createTeam, getFirstTeam, resetBehavioralCohortsDatabase, resetTestDatabase } from '~/tests/helpers/sql'

import { Hub, Team } from '../../src/types'
import { createRedisV2PoolFromConfig } from '../common/redis/redis-v2'
import { FixtureHogFlowBuilder } from './_tests/builders/hogflow.builder'
import { HOG_FILTERS_EXAMPLES, HOG_FLOW_MASK_EXAMPLES } from './_tests/examples'
import {
    createHogExecutionGlobals,
    insertCohortMembership,
    insertHogFunctionTemplate,
    insertIntegration,
} from './_tests/fixtures'
import { hideHogFlowsFromReplica, insertHogFlow } from './_tests/fixtures-hogflows'
import { CdpApi } from './cdp-api'
import { CdpCyclotronWorkerBatchResolve } from './consumers/cdp-cyclotron-worker-batch-resolve.consumer'
import { CdpCyclotronWorkerEmailSandbox } from './consumers/cdp-cyclotron-worker-email-sandbox.consumer'
import { CdpCyclotronWorkerEmail } from './consumers/cdp-cyclotron-worker-email.consumer'
import { CdpCyclotronWorkerHogFlow } from './consumers/cdp-cyclotron-worker-hogflow.consumer'
import { CdpDatawarehouseEventsConsumer } from './consumers/cdp-data-warehouse-events.consumer'
import { CdpEventsConsumer } from './consumers/cdp-events.consumer'
import { CdpHogflowSubscriptionMatcherConsumer } from './consumers/cdp-hogflow-subscription-matcher.consumer'
import { createCdpOutputsRegistry } from './outputs/registry'
import {
    CyclotronV2DequeuedJob,
    CyclotronV2Janitor,
    CyclotronV2Manager,
    CyclotronV2Worker,
    JANITOR_POISON_PILL_ERROR_KIND,
} from './services/cyclotron-v2'
import {
    HOGFLOW_BATCH_RESOLVE_QUEUE,
    MAX_RESOLVER_ATTEMPTS,
    serializeResolverState,
} from './services/hogflows/batch-resolver.types'
import { HogFlowBatchPersonQueryService } from './services/hogflows/hogflow-batch-person-query.service'
import { CyclotronJobQueueKafka } from './services/job-queue/job-queue-kafka'
import { CyclotronJobQueuePostgresV2 } from './services/job-queue/job-queue-postgres-v2'
import { CyclotronJobQueueRateLimitedPostgresV2 } from './services/job-queue/job-queue-rate-limited-postgres-v2'
import { JobQueue } from './services/job-queue/job-queue.interface'
import { createFrequencyCapValkeyPool } from './services/messaging/frequency-cap-valkey-pool'
import { HogInvocationResultsService } from './services/monitoring/hog-invocation-results.service'
import { RateLimiterService } from './services/rate-limiter/rate-limiter.service'
import { CYCLOTRON_QUEUE_ROLES, HogFunctionInvocationGlobals } from './types'
import { convertBatchHogFlowRequestToHogFunctionInvocationGlobals } from './utils'
import { convertToHogFunctionFilterGlobal } from './utils/hog-function-filtering'

const ActualKafkaProducerWrapper = jest.requireActual('~/common/kafka/producer').KafkaProducerWrapper

const mockDnsResolveMx = jest.fn()
const mockDnsResolve4 = jest.fn()
const mockDnsResolve6 = jest.fn()

jest.mock('node:dns/promises', () => ({
    Resolver: jest.fn().mockImplementation(() => ({
        resolveMx: mockDnsResolveMx,
        resolve4: mockDnsResolve4,
        resolve6: mockDnsResolve6,
    })),
}))

const CYCLOTRON_NODE_DB_URL =
    process.env.CYCLOTRON_NODE_DATABASE_URL ?? 'postgres://posthog:posthog@localhost:5432/test_cyclotron_node'

describe('Workflows E2E (postgres-v2)', () => {
    jest.setTimeout(30000)

    let eventsConsumer: CdpEventsConsumer
    let dwhConsumer: CdpDatawarehouseEventsConsumer
    let hogflowWorker: CdpCyclotronWorkerHogFlow
    let hogflowQueue: JobQueue

    let hub: Hub
    let kafkaProducer: KafkaProducerWrapper
    let mockProducerObserver: KafkaProducerObserver
    let team: Team
    let globals: HogFunctionInvocationGlobals
    let mockPersonRepo: jest.Mocked<PersonReadRepository>
    let cyclotronPool: Pool
    let deps: ReturnType<typeof createCdpConsumerDeps>

    beforeAll(() => {
        cyclotronPool = new Pool({
            connectionString: CYCLOTRON_NODE_DB_URL,
        })
    })

    afterAll(async () => {
        await cyclotronPool.end()
    })

    beforeEach(async () => {
        MockKafkaProducerWrapper.create = jest.fn((...args) => {
            return ActualKafkaProducerWrapper.create(...args)
        })

        await ensureKafkaTopics(TEST_KAFKA_TOPICS)
        await resetTestDatabase()
        await cyclotronPool.query('DELETE FROM cyclotron_jobs')

        hub = await createHub()

        kafkaProducer = await ActualKafkaProducerWrapper.create(hub.KAFKA_CLIENT_RACK)
        mockProducerObserver = new KafkaProducerObserver(kafkaProducer)

        team = await getFirstTeam(hub.postgres)
        mockProducerObserver.resetKafkaProducer()

        hub.CDP_CYCLOTRON_BATCH_DELAY_MS = 50
        hub.CDP_FETCH_RETRIES = 2
        hub.CDP_FETCH_BACKOFF_BASE_MS = 50

        await insertHogFunctionTemplate(hub.postgres, {
            id: 'template-workflows-e2e-fetch',
            name: 'Workflows E2E Fetch',
            code: `
            let res := fetch(inputs.url, {'method': inputs.method});
            print('Fetch result:', res.status);
            `,
            inputs_schema: [
                { key: 'url', type: 'string', required: true },
                { key: 'method', type: 'string', required: false },
            ],
        })

        mockPersonRepo = {
            fetchPerson: jest.fn().mockResolvedValue(undefined),
            fetchPersonsByDistinctIds: jest.fn().mockResolvedValue([]),
            fetchPersonsByPersonIds: jest.fn().mockResolvedValue([]),
            fetchDistinctIdsForPersons: jest.fn().mockResolvedValue({}),
        }

        deps = { ...createCdpConsumerDeps(hub, kafkaProducer), personRepository: mockPersonRepo }

        const kafkaQueue = new CyclotronJobQueueKafka(hub.KAFKA_CLIENT_RACK, hub, hub.CONSUMER_BATCH_SIZE)

        hogflowQueue = new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)

        eventsConsumer = new CdpEventsConsumer(hub, deps, {
            hogQueue: kafkaQueue,
            hogflowQueue,
        })
        dwhConsumer = new CdpDatawarehouseEventsConsumer(hub, deps, {
            hogQueue: kafkaQueue,
            hogflowQueue,
        })
        await Promise.all([kafkaQueue.startAsProducer(), hogflowQueue.startAsProducer()])

        hogflowWorker = new CdpCyclotronWorkerHogFlow(hub, deps, hogflowQueue)
        await hogflowWorker.start()

        mockFetch.mockResolvedValue({
            status: 200,
            headers: { 'Content-Type': 'application/json' },
            json: () => Promise.resolve({ success: true }),
            text: () => Promise.resolve(JSON.stringify({ success: true })),
            dump: () => Promise.resolve(),
        })
    })

    afterEach(async () => {
        await Promise.all([eventsConsumer?.stop() ?? Promise.resolve(), hogflowWorker?.stop() ?? Promise.resolve()])
        await kafkaProducer.disconnect()
        await closeHub(hub)
        mockProducerObserver.resetKafkaProducer()
    })

    function createGlobals(
        overrides: Partial<HogFunctionInvocationGlobals['event']> = {}
    ): HogFunctionInvocationGlobals {
        return createHogExecutionGlobals({
            project: { id: team.id } as any,
            event: {
                uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
                event: '$pageview',
                properties: {
                    $current_url: 'https://posthog.com',
                    $lib_version: '1.0.0',
                },
                timestamp: '2024-09-03T09:00:00Z',
                ...overrides,
            } as any,
        })
    }

    const statusColumn = 'status'

    async function queryCyclotronJobs(): Promise<any[]> {
        const result = await cyclotronPool.query(`SELECT * FROM cyclotron_jobs ORDER BY created ASC`)
        return result.rows
    }

    async function triggerWorkflow(eventGlobals: HogFunctionInvocationGlobals): Promise<void> {
        const { backgroundTask } = await eventsConsumer.processBatch([eventGlobals])
        await backgroundTask
    }

    async function setWorkflowEncryptedInputs(
        workflowId: string,
        secretsByActionId: Record<string, Record<string, { value: unknown }>>
    ): Promise<void> {
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `UPDATE posthog_hogflow SET encrypted_inputs = $2 WHERE id = $1`,
            [workflowId, hub.encryptedFields.encrypt(JSON.stringify(secretsByActionId))],
            'setWorkflowEncryptedInputs'
        )
    }

    function createDwhGlobals(
        tableName: string,
        rowProperties: Record<string, any> = {}
    ): HogFunctionInvocationGlobals {
        return createHogExecutionGlobals({
            project: { id: team.id } as any,
            event: {
                uuid: new UUIDT().toString(),
                event: '$warehouse_source_row',
                distinct_id: '',
                properties: { ...rowProperties, $source_table: tableName },
                timestamp: '2024-09-03T09:00:00Z',
            } as any,
        })
    }

    async function triggerDwhWorkflow(rowGlobals: HogFunctionInvocationGlobals): Promise<void> {
        const { backgroundTask } = await dwhConsumer.processBatch([rowGlobals])
        await backgroundTask
    }

    async function createWorkflow(
        workflow: Parameters<FixtureHogFlowBuilder['withWorkflow']>[0],
        opts?: { name?: string }
    ): Promise<string> {
        const flow = await createWorkflowFlow(workflow, opts)
        return flow.id
    }

    async function createWorkflowFlow(
        workflow: Parameters<FixtureHogFlowBuilder['withWorkflow']>[0],
        opts?: { name?: string; conversion?: HogFlow['conversion']; exitCondition?: HogFlow['exit_condition'] }
    ): Promise<HogFlow> {
        const builder = new FixtureHogFlowBuilder().withTeamId(team.id).withStatus('active').withWorkflow(workflow)
        if (opts?.name) {
            builder.withName(opts.name)
        }
        if (opts?.conversion) {
            builder.withConversion(opts.conversion)
        }
        if (opts?.exitCondition) {
            builder.withExitCondition(opts.exitCondition)
        }
        const flow = builder.build()
        await insertHogFlow(hub.postgres, flow)
        return flow
    }

    async function triggerBatchWorkflow(hogFlow: HogFlow, personUuid: string): Promise<void> {
        const invocationGlobals = convertBatchHogFlowRequestToHogFunctionInvocationGlobals({
            team,
            personId: personUuid,
            siteUrl: hub.SITE_URL,
        })
        const filterGlobals = convertToHogFunctionFilterGlobal(invocationGlobals)
        const invocation = {
            id: new UUIDT().toString(),
            state: {
                event: invocationGlobals.event,
                personId: personUuid,
                actionStepCount: 0,
                variables: {},
            },
            teamId: team.id,
            functionId: hogFlow.id,
            parentRunId: new UUIDT().toString(),
            hogFlow,
            person: invocationGlobals.person,
            filterGlobals,
            queue: 'hogflow' as const,
            queuePriority: 1,
        }
        await hogflowQueue.queueInvocations([invocation])
    }

    const trigger = () =>
        ({
            type: 'trigger' as const,
            config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
        }) as const

    const fetchAction = (url: string, method = 'POST') => ({
        type: 'function' as const,
        config: {
            template_id: 'template-workflows-e2e-fetch',
            inputs: { url: { value: url }, method: { value: method } },
        },
    })

    const delayAction = (duration: string) => ({
        type: 'delay' as const,
        config: { delay_duration: duration },
    })

    const delayUntilAction = (offset?: string) => ({
        type: 'delay' as const,
        config: {
            delay_until: {
                expression: 'properties.expires_at',
                bytecode: ['_H', 1, 32, 'expires_at', 32, 'properties', 1, 2],
                ...(offset ? { offset } : {}),
            },
        },
    })

    const exitAction = () => ({ type: 'exit' as const, config: {} })

    const eventNameBytecode = (eventName: string): any[] => ['_H', 1, 32, eventName, 32, 'event', 1, 1, 11]
    const eventNameFilter = (eventName: string) => ({
        filters: { events: [{ id: eventName }], bytecode: eventNameBytecode(eventName) },
    })
    const actionFilter = (eventName: string, actionId: number) => ({
        filters: { actions: [{ id: actionId, type: 'actions' }], events: [], bytecode: eventNameBytecode(eventName) },
    })
    const emptyEventFilter = () => ({ filters: { events: [], bytecode: ['_H', 1, 29] } })
    const emptyConditionFilters = () => ({ bytecode: ['_H', 1, 29], properties: [] })
    const personPropertyConditionFilters = (key: string, value: string): any => ({
        bytecode: ['_H', 1, 32, value, 32, key, 32, 'properties', 32, 'person', 1, 3, 11],
        properties: [{ key, value, type: 'person', operator: 'exact' }],
    })

    describe('simple workflow: trigger → function → exit', () => {
        let workflowId: string

        beforeEach(async () => {
            workflowId = await createWorkflow({
                actions: {
                    trigger: trigger(),
                    function_1: fetchAction('https://example.com/webhook'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
            globals = createGlobals()
        })

        it('should execute the workflow end-to-end through v2', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)

            expect(mockFetch).toHaveBeenCalledWith(
                'https://example.com/webhook',
                expect.objectContaining({ method: 'POST' })
            )

            await waitForExpect(() => {
                const metrics = mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow')
                expect(metrics.length).toBeGreaterThanOrEqual(1)
            }, 5000)

            await waitForExpect(() => {
                const logs = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)
                expect(logs.length).toBeGreaterThanOrEqual(1)
            }, 5000)
        })

        it('mirrors every metric of the run under the workflow version that produced it', async () => {
            await triggerWorkflow(globals)

            const namesFor = (appSource: string, appSourceId: string): string[] =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === appSource && m.value.app_source_id === appSourceId)
                    .map((m: any) => m.value.metric_name)
                    .sort()

            await waitForExpect(() => {
                expect(namesFor('hog_flow', workflowId)).toContain('succeeded')
                expect(namesFor('hog_flow_version', `${workflowId}/1`)).toEqual(namesFor('hog_flow', workflowId))
            }, 10000)
        })
    })

    describe('workflow with a secret function input: trigger → function → exit', () => {
        const secretApiKey = 'workflows-e2e-secret-api-key-0000'
        let workflowId: string

        beforeEach(async () => {
            await insertHogFunctionTemplate(hub.postgres, {
                id: 'template-workflows-e2e-secret-fetch',
                name: 'Workflows E2E Secret Fetch',
                code: `
                let res := fetch(inputs.url, {'method': 'POST', 'headers': {'Authorization': f'Bearer {inputs.api_key}'}});
                print('Fetch result:', res.status);
                `,
                inputs_schema: [
                    { key: 'url', type: 'string', required: true },
                    { key: 'api_key', type: 'string', required: true, secret: true },
                ],
            })

            workflowId = await createWorkflow({
                actions: {
                    trigger: trigger(),
                    send_with_secret: {
                        type: 'function',
                        config: {
                            template_id: 'template-workflows-e2e-secret-fetch',
                            inputs: { url: { value: 'https://example.com/secret-webhook' } },
                        },
                    },
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'send_with_secret', type: 'continue' },
                    { from: 'send_with_secret', to: 'exit', type: 'continue' },
                ],
            })

            await setWorkflowEncryptedInputs(workflowId, { send_with_secret: { api_key: { value: secretApiKey } } })
            globals = createGlobals()
        })

        it('sends the decrypted secret and keeps it out of logs and stored jobs', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith(
                'https://example.com/secret-webhook',
                expect.objectContaining({
                    method: 'POST',
                    headers: expect.objectContaining({ Authorization: `Bearer ${secretApiKey}` }),
                })
            )

            await waitForExpect(() => {
                const logs = mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)
                    .filter((m: any) => m.value.log_source_id === workflowId)
                expect(logs.map((m: any) => m.value.message)).toContainEqual(
                    expect.stringContaining('Fetch result:, 200')
                )
                expect(JSON.stringify(logs)).not.toContain(secretApiKey)
            }, 5000)

            expect(JSON.stringify(await queryCyclotronJobs())).not.toContain(secretApiKey)
        })
    })

    describe('workflow with webhook secret headers: trigger → webhook → exit', () => {
        const token = 'workflows-e2e-secret-headers-token-0000'
        const apiKey = 'workflows-e2e-secret-headers-api-key-0000'
        const webhookUrl = 'https://example.com/secret-headers-webhook'
        let workflowId: string
        let releaseRetry: () => void = () => {}

        const fetchResponse = (status: number) => ({
            status,
            json: () => Promise.resolve({}),
            text: () => Promise.resolve('{}'),
            headers: { 'Content-Type': 'application/json' },
            dump: () => Promise.resolve(),
        })

        beforeEach(async () => {
            await insertHogFunctionTemplate(hub.postgres, {
                id: 'template-webhook',
                name: webhookTemplate.name,
                code: webhookTemplate.code,
                inputs_schema: webhookTemplate.inputs_schema,
            })

            workflowId = await createWorkflow({
                actions: {
                    trigger: trigger(),
                    send_webhook: {
                        type: 'function',
                        config: {
                            template_id: 'template-webhook',
                            inputs: {
                                url: { value: webhookUrl },
                                method: { value: 'POST' },
                                body: { value: { event: '{event.event}' } },
                                headers: {
                                    value: {
                                        'Content-Type': 'application/json',
                                        authorization: 'plaintext-authorization',
                                    },
                                },
                                debug: { value: true },
                            },
                        },
                    },
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'send_webhook', type: 'continue' },
                    { from: 'send_webhook', to: 'exit', type: 'continue' },
                ],
            })
            await setWorkflowEncryptedInputs(workflowId, {
                send_webhook: { secret_headers: { value: { Authorization: `Bearer ${token}`, 'X-Api-Key': apiKey } } },
            })

            let attempts = 0
            const retryGate = new Promise<void>((resolve) => {
                releaseRetry = resolve
            })
            mockFetch.mockImplementation(async () => {
                attempts += 1
                if (attempts > 1) {
                    await retryGate
                }
                return fetchResponse(attempts === 1 ? 500 : 200)
            })
            globals = createGlobals()
        })

        it('merges the decrypted secret headers on both attempts and keeps them off the fetch parameters', async () => {
            try {
                await triggerWorkflow(globals)

                await waitForExpect(() => {
                    expect(mockFetch).toHaveBeenCalledTimes(2)
                }, 10000)

                const blobs = (await queryCyclotronJobs()).map((row: any) =>
                    parseJSON((row.state as Buffer).toString('utf-8'))
                )
                const fetchBlob = blobs.find((blob: any) => blob.queueParameters?.type === 'fetch')
                expect(fetchBlob).toBeDefined()
                expect(fetchBlob.queueParameters).toMatchObject({
                    secret_headers_input: 'secret_headers',
                    headers: { 'Content-Type': 'application/json', authorization: 'plaintext-authorization' },
                })
                expect(JSON.stringify(fetchBlob.queueParameters)).not.toContain(token)
                expect(JSON.stringify(fetchBlob.queueParameters)).not.toContain(apiKey)
            } finally {
                releaseRetry()
            }

            for (const [url, options] of mockFetch.mock.calls as [string, any][]) {
                expect(url).toEqual(webhookUrl)
                expect(options.headers).toMatchObject({
                    Authorization: `Bearer ${token}`,
                    'X-Api-Key': apiKey,
                    'Content-Type': 'application/json',
                })
                expect(Object.keys(options.headers).filter((name) => name.toLowerCase() === 'authorization')).toEqual([
                    'Authorization',
                ])
            }

            await waitForExpect(() => {
                const messages = mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)
                    .filter((m: any) => m.value.log_source_id === workflowId)
                    .map((m: any) => m.value.message as string)
                expect(messages).toContainEqual(
                    expect.stringContaining('HTTP fetch failed on attempt 1 with status code 500. Retrying.')
                )
                expect(messages).toContainEqual(expect.stringContaining('Response, 200'))
                const requestLogs = messages.filter((message) => message.includes('Request, '))
                expect(requestLogs).toHaveLength(1)
                expect(requestLogs[0]).toContain('"secret_headers_input":"secret_headers"')
                expect(requestLogs[0]).not.toContain('X-Api-Key')
                expect(JSON.stringify(messages)).not.toContain(token)
            }, 5000)
        })
    })

    describe('delay workflow: trigger → delay → function → exit', () => {
        beforeEach(async () => {
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    delay_1: delayAction('0.5s'),
                    function_1: fetchAction('https://example.com/delayed-webhook'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'delay_1', type: 'continue' },
                    { from: 'delay_1', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
            globals = createGlobals()
        })

        it('should reschedule on delay and execute function after delay passes', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                const rescheduled = jobs.filter(
                    (j: any) => j.status === 'available' && new Date(j.scheduled) > new Date()
                )
                expect(rescheduled.length).toBe(1)
            }, 5000)

            expect(mockFetch).not.toHaveBeenCalled()

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)

            expect(mockFetch).toHaveBeenCalledWith(
                'https://example.com/delayed-webhook',
                expect.objectContaining({ method: 'POST' })
            )

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                const terminal = jobs.filter(
                    (j: any) => j.status === 'completed' || j.status === 'failed' || j.status === 'canceled'
                )
                expect(terminal.length).toBeGreaterThanOrEqual(1)
            }, 5000)
        })
    })

    describe('sandbox email workflow: trigger → email_sandbox → delay → exit', () => {
        let sandboxWorker: CdpCyclotronWorkerEmailSandbox | undefined

        beforeEach(async () => {
            hub.WORKFLOWS_SANDBOX_SENDER_ENABLED = true
            await hogflowWorker.stop()
            await hogflowQueue.startAsProducer()
            hogflowWorker = new CdpCyclotronWorkerHogFlow(
                hub,
                deps,
                new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)
            )
            await hogflowWorker.start()

            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    email: {
                        type: 'email_sandbox',
                        on_error: 'continue',
                        output_variable: { key: 'email_result' },
                        config: {
                            inputs: {
                                email: {
                                    templating: 'liquid',
                                    value: { to: { email: 'member@example.com' }, subject: 'Hi', text: 'Hello' },
                                },
                            },
                        },
                    },
                    delay_1: delayAction('0.5s'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'email', type: 'continue' },
                    { from: 'email', to: 'delay_1', type: 'continue' },
                    { from: 'delay_1', to: 'exit', type: 'continue' },
                ],
            })
            globals = createGlobals()
        })

        afterEach(async () => {
            await sandboxWorker?.stop()
            sandboxWorker = undefined
        })

        it('waits on the sandbox queue until the sandbox worker hands the step back, then runs the next action', async () => {
            const jobState = (job: any): any => parseJSON(job.state.toString('utf-8')).state
            await triggerWorkflow(globals)

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.map((j: any) => [j.queue_name, j.status])).toEqual([['emailsandbox', 'available']])
            }, 5000)
            const [parked] = await queryCyclotronJobs()
            expect(jobState(parked).currentAction.id).toBe('email')

            sandboxWorker = new CdpCyclotronWorkerEmailSandbox(
                hub,
                deps,
                new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)
            )
            await sandboxWorker.start()

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.map((j: any) => [j.queue_name, j.status])).toEqual([['hogflow', 'completed']])
            }, 10000)
            const [completed] = await queryCyclotronJobs()
            expect(jobState(completed)).toMatchObject({
                currentAction: { id: 'delay_1' },
                variables: { email_result: { status: 'failed', reason: 'sandbox_worker_unavailable' } },
            })
        })
    })

    describe('delay until a date carried by the data', () => {
        const workflowWaitingUntil = async (offset?: string): Promise<void> => {
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    delay_1: delayUntilAction(offset),
                    function_1: fetchAction('https://example.com/reminder'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'delay_1', type: 'continue' },
                    { from: 'delay_1', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
        }

        it('parks until the date on the event, then continues', async () => {
            const expiresAt = DateTime.utc().plus({ seconds: 0.5 })
            await workflowWaitingUntil()
            await triggerWorkflow(createGlobals({ properties: { expires_at: expiresAt.toISO() } } as any))
            await waitForExpect(async () => {
                const parked = (await queryCyclotronJobs()).filter(
                    (j: any) => j[statusColumn] === 'available' && new Date(j.scheduled) > new Date()
                )
                expect(parked).toHaveLength(1)
                const scheduled = DateTime.fromJSDate(new Date(parked[0].scheduled)).toUTC()
                expect(Math.abs(scheduled.diff(expiresAt).as('seconds'))).toBeLessThan(2)
            }, 5000)

            expect(mockFetch).not.toHaveBeenCalled()

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 15000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/reminder', expect.anything())
        })

        it('continues straight away when the date has already passed', async () => {
            await workflowWaitingUntil()
            await triggerWorkflow(
                createGlobals({ properties: { expires_at: DateTime.utc().minus({ days: 5 }).toISO() } } as any)
            )

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
        })

        it('fires before the date when an offset asks for it', async () => {
            await workflowWaitingUntil('-1h')
            await triggerWorkflow(
                createGlobals({ properties: { expires_at: DateTime.utc().plus({ hours: 1 }).toISO() } } as any)
            )

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
        })

        it('aborts instead of sending when the date cannot be worked out', async () => {
            await workflowWaitingUntil()
            await triggerWorkflow(createGlobals({ properties: {} } as any))

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.filter((j: any) => j[statusColumn] === 'failed')).toHaveLength(1)
            }, 10000)
            expect(mockFetch).not.toHaveBeenCalled()
        })
    })

    describe('conditional branch workflow', () => {
        beforeEach(async () => {
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    branch: {
                        type: 'conditional_branch',
                        config: {
                            conditions: [
                                { filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters },
                                { filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters },
                            ],
                        },
                    },
                    function_a: fetchAction('https://example.com/branch-a'),
                    function_b: fetchAction('https://example.com/branch-b'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'branch', type: 'continue' },
                    { from: 'branch', to: 'function_a', type: 'branch', index: 0 },
                    { from: 'branch', to: 'function_b', type: 'branch', index: 1 },
                    { from: 'function_a', to: 'exit', type: 'continue' },
                    { from: 'function_b', to: 'exit', type: 'continue' },
                ],
            })
        })

        it('should take branch A when event matches the first condition', async () => {
            globals = createGlobals({
                event: '$pageview',
                properties: { $current_url: 'https://posthog.com/pricing' },
            })
            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)

            expect(mockFetch).toHaveBeenCalledWith('https://example.com/branch-a', expect.anything())
        })
    })

    describe('cohort condition workflow', () => {
        const COHORT_ID = 4242
        const PERSON_UUID = 'a5f478a1-1d34-4c8a-a0b5-6a3b62e3f8a1'

        const cohortConditionFilters = (cohortId: number): Record<string, any> => ({
            bytecode: ['_H', 1, 33, cohortId, 32, 'cohort_ids', 1, 1, 2, 'inCohort', 2],
            properties: [{ key: 'id', type: 'cohort', value: cohortId }],
        })

        beforeEach(async () => {
            await resetBehavioralCohortsDatabase(hub.postgres)
            mockPersonRepo.fetchPersonsByDistinctIds.mockResolvedValue([
                {
                    id: '1',
                    uuid: PERSON_UUID,
                    team_id: team.id,
                    properties: {},
                    created_at: DateTime.utc(),
                    version: 1,
                    is_identified: true,
                    is_user_id: null,
                    last_seen_at: null,
                    distinct_id: 'distinct_id',
                },
            ])
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    branch: {
                        type: 'conditional_branch',
                        config: {
                            conditions: [{ filters: cohortConditionFilters(COHORT_ID) }],
                        },
                    },
                    function_member: fetchAction('https://example.com/in-cohort'),
                    function_non_member: fetchAction('https://example.com/not-in-cohort'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'branch', type: 'continue' },
                    { from: 'branch', to: 'function_member', type: 'branch', index: 0 },
                    { from: 'branch', to: 'function_non_member', type: 'continue' },
                    { from: 'function_member', to: 'exit', type: 'continue' },
                    { from: 'function_non_member', to: 'exit', type: 'continue' },
                ],
            })
            globals = createGlobals()
        })

        it.each([
            ['a membership row', true, 'https://example.com/in-cohort'],
            ['an in_cohort=false row (person left)', false, 'https://example.com/not-in-cohort'],
        ])('routes a person with %s down the right branch', async (_name, inCohort, expectedUrl) => {
            await insertCohortMembership(hub.postgres, {
                team_id: team.id,
                cohort_id: COHORT_ID,
                person_id: PERSON_UUID,
                in_cohort: inCohort,
            })

            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith(expectedUrl, expect.anything())
        })

        it('routes a person the pipeline never wrote a row for as a non-member', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/not-in-cohort', expect.anything())
        })
    })

    describe('workflow disabled mid-execution', () => {
        let hogFlowId: string

        beforeEach(async () => {
            hogFlowId = await createWorkflow({
                actions: {
                    trigger: trigger(),
                    delay_1: delayAction('0.5s'),
                    function_1: fetchAction('https://example.com/should-not-fire'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'delay_1', type: 'continue' },
                    { from: 'delay_1', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
            globals = createGlobals()
        })

        it('should cancel the job when workflow is archived during delay', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.some((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
            }, 5000)

            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET status = 'archived' WHERE id = $1`,
                [hogFlowId],
                'archiveHogFlow'
            )
            ;(hogflowWorker as any).hogFlowManager.lazyLoader.markForRefresh(hogFlowId)

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                const canceled = jobs.filter((j: any) => j.status === 'canceled')
                expect(canceled.length).toBe(1)
            }, 10000)

            expect(mockFetch).not.toHaveBeenCalled()

            await waitForExpect(() => {
                const metricNames = mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow' && m.value.app_source_id === hogFlowId)
                    .map((m: any) => m.value.metric_name)
                expect(metricNames).toContain('canceled')
                expect(metricNames).not.toContain('succeeded')
            }, 5000)
        })
    })

    describe('live edit while a run is parked (follow-live contract)', () => {
        async function waitForParkedJob(): Promise<void> {
            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.some((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
            }, 5000)
        }

        async function applyLiveEdit(flow: HogFlow): Promise<void> {
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET actions = $2, edges = $3, updated_at = NOW() WHERE id = $1`,
                [flow.id, JSON.stringify(flow.actions), JSON.stringify(flow.edges)],
                'liveEditHogFlow'
            )
            ;(hogflowWorker as any).hogFlowManager.lazyLoader.markForRefresh(flow.id)
        }

        async function wakeParkedJobsNow(): Promise<void> {
            await cyclotronPool.query(
                `UPDATE cyclotron_jobs SET scheduled = NOW() WHERE ${statusColumn} = 'available' AND scheduled > NOW()`
            )
        }

        function shortenDelay(flow: HogFlow, actionId: string): void {
            const delay = flow.actions.find((a) => a.id === actionId)!
            ;(delay.config as any).delay_duration = '0.5s'
        }

        it('a content edit made while parked on an upstream delay is honored on wake', async () => {
            const flow = await createWorkflowFlow({
                actions: {
                    trigger: trigger(),
                    delay_1: delayAction('2m'),
                    function_1: fetchAction('https://example.com/content-v1'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'delay_1', type: 'continue' },
                    { from: 'delay_1', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
            await triggerWorkflow(createGlobals())
            await waitForParkedJob()

            const functionAction = flow.actions.find((a) => a.id === 'function_1')!
            ;(functionAction.config as any).inputs.url.value = 'https://example.com/content-v2'
            shortenDelay(flow, 'delay_1')
            await applyLiveEdit(flow)
            await wakeParkedJobsNow()

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/content-v2', expect.anything())
        })

        it("rerouting the parked step's edge does not re-run earlier steps or run the old target", async () => {
            const flow = await createWorkflowFlow({
                actions: {
                    trigger: trigger(),
                    function_a: fetchAction('https://example.com/step-a'),
                    delay_1: delayAction('2m'),
                    function_b: fetchAction('https://example.com/step-b'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'function_a', type: 'continue' },
                    { from: 'function_a', to: 'delay_1', type: 'continue' },
                    { from: 'delay_1', to: 'function_b', type: 'continue' },
                    { from: 'function_b', to: 'exit', type: 'continue' },
                ],
            })
            await triggerWorkflow(createGlobals())
            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledWith('https://example.com/step-a', expect.anything())
            }, 10000)
            await waitForParkedJob()

            const functionB = flow.actions.find((a) => a.id === 'function_b')!
            flow.actions.push({
                ...functionB,
                id: 'function_c',
                config: {
                    ...(functionB.config as any),
                    inputs: { url: { value: 'https://example.com/step-c' }, method: { value: 'POST' } },
                },
            })
            flow.edges = [
                { from: 'trigger', to: 'function_a', type: 'continue' },
                { from: 'function_a', to: 'delay_1', type: 'continue' },
                { from: 'delay_1', to: 'function_c', type: 'continue' },
                { from: 'function_c', to: 'exit', type: 'continue' },
            ]
            shortenDelay(flow, 'delay_1')
            await applyLiveEdit(flow)
            await wakeParkedJobsNow()

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledWith('https://example.com/step-c', expect.anything())
            }, 10000)

            const urls = mockFetch.mock.calls.map((call) => call[0])
            expect(urls.filter((u) => u === 'https://example.com/step-a')).toHaveLength(1)
            expect(urls.filter((u) => u === 'https://example.com/step-b')).toHaveLength(0)
            expect(urls.filter((u) => u === 'https://example.com/step-c')).toHaveLength(1)
        })

        it('deleting the step a run is parked on exits the run gracefully on wake', async () => {
            const flow = await createWorkflowFlow({
                actions: {
                    trigger: trigger(),
                    delay_1: delayAction('2m'),
                    function_1: fetchAction('https://example.com/should-not-fire'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'delay_1', type: 'continue' },
                    { from: 'delay_1', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
            await triggerWorkflow(createGlobals())
            await waitForParkedJob()

            flow.actions = flow.actions.filter((a) => a.id !== 'delay_1')
            flow.edges = [
                { from: 'trigger', to: 'function_1', type: 'continue' },
                { from: 'function_1', to: 'exit', type: 'continue' },
            ]
            await applyLiveEdit(flow)
            await wakeParkedJobsNow()

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.filter((j: any) => j.status === 'completed')).toHaveLength(1)
            }, 10000)
            expect(mockFetch).not.toHaveBeenCalled()

            await waitForExpect(() => {
                const metricNames = mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow')
                    .map((m: any) => m.value.metric_name)
                expect(metricNames).toContain('exited_workflow_changed')
                expect(metricNames).not.toContain('failed')
            }, 5000)
        })
    })

    describe('multiple workflows matching same event', () => {
        const simpleFetchWorkflow = (url: string) => ({
            actions: {
                trigger: trigger(),
                function_1: fetchAction(url),
                exit: exitAction(),
            },
            edges: [
                { from: 'trigger', to: 'function_1', type: 'continue' as const },
                { from: 'function_1', to: 'exit', type: 'continue' as const },
            ],
        })

        beforeEach(async () => {
            await createWorkflow(simpleFetchWorkflow('https://example.com/workflow-a'), { name: 'Workflow A' })
            await createWorkflow(simpleFetchWorkflow('https://example.com/workflow-b'), { name: 'Workflow B' })
            globals = createGlobals()
        })

        it('should execute both workflows independently', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(2)
            }, 10000)

            const urls = mockFetch.mock.calls.map((call) => call[0])
            expect(urls).toContain('https://example.com/workflow-a')
            expect(urls).toContain('https://example.com/workflow-b')
        })
    })

    describe('wait_until_condition: condition matches immediately', () => {
        beforeEach(async () => {
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    wait_condition: {
                        type: 'wait_until_condition',
                        config: {
                            condition: {
                                filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters,
                            },
                            max_wait_duration: '10s',
                        },
                    },
                    function_matched: fetchAction('https://example.com/condition-matched'),
                    function_timeout: fetchAction('https://example.com/condition-timed-out'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'wait_condition', type: 'continue' },
                    { from: 'wait_condition', to: 'function_matched', type: 'branch', index: 0 },
                    { from: 'wait_condition', to: 'function_timeout', type: 'continue' },
                    { from: 'function_matched', to: 'exit', type: 'continue' },
                    { from: 'function_timeout', to: 'exit', type: 'continue' },
                ],
            })
            globals = createGlobals({
                event: '$pageview',
                properties: { $current_url: 'https://posthog.com' },
            })
        })

        it('should take the matched branch without rescheduling', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)

            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })
    })

    describe('wait_until_condition: condition never matches, times out', () => {
        beforeEach(async () => {
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    wait_condition: {
                        type: 'wait_until_condition',
                        config: {
                            condition: {
                                filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters,
                            },
                            max_wait_duration: '0.5s',
                        },
                    },
                    function_1: fetchAction('https://example.com/after-wait-timeout'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'wait_condition', type: 'continue' },
                    { from: 'wait_condition', to: 'exit', type: 'branch', index: 0 },
                    { from: 'wait_condition', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
            globals = createGlobals()
        })

        it('should reschedule while polling, then continue after max_wait expires', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                const rescheduled = jobs.filter(
                    (j: any) => j.status === 'available' && new Date(j.scheduled) > new Date()
                )
                expect(rescheduled.length).toBe(1)
            }, 5000)

            expect(mockFetch).not.toHaveBeenCalled()

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)

            expect(mockFetch).toHaveBeenCalledWith('https://example.com/after-wait-timeout', expect.anything())
        })
    })

    describe('wait_until_condition: subscription matcher wakes parked jobs', () => {
        let matcher: CdpHogflowSubscriptionMatcherConsumer

        const createWaitUntilWorkflow = (waitConfig: Record<string, any>): Promise<string> =>
            createWorkflow({
                actions: {
                    trigger: trigger(),
                    wait_condition: { type: 'wait_until_condition', config: waitConfig },
                    function_matched: fetchAction('https://example.com/condition-matched'),
                    function_timeout: fetchAction('https://example.com/timed-out'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'wait_condition', type: 'continue' },
                    { from: 'wait_condition', to: 'function_matched', type: 'branch', index: 0 },
                    { from: 'wait_condition', to: 'function_timeout', type: 'continue' },
                    { from: 'function_matched', to: 'exit', type: 'continue' },
                    { from: 'function_timeout', to: 'exit', type: 'continue' },
                ],
            })

        const expectParked = async (): Promise<void> => {
            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.some((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
            }, 5000)
            expect(mockFetch).not.toHaveBeenCalled()
        }

        beforeEach(() => {
            matcher = new CdpHogflowSubscriptionMatcherConsumer(
                {
                    ...hub,
                    CDP_HOGFLOW_SUBSCRIPTION_MATCHER_COMBINED_LOOKUP: true,
                    CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PREPARED_LOOKUPS: true,
                },
                deps
            )
        })

        afterEach(async () => {
            await matcher?.stop().catch(() => {})
        })

        it('wakes a parked job and takes the matched branch when a subscribed event fires', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters },
                events: [eventNameFilter('wakeup_event')],
                max_wait_duration: '5m',
            })
            await triggerWorkflow(createGlobals())
            await expectParked()

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'wakeup_event' })])

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('wakes a run whose wait event fired while a worker still held the run', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters },
                events: [eventNameFilter('wakeup_event')],
                max_wait_duration: '5m',
            })
            let openGate!: () => void
            const gate = new Promise<void>((resolve) => (openGate = resolve))
            mockPersonRepo.fetchPersonsByDistinctIds.mockImplementation(async () => {
                await gate
                return []
            })

            await triggerWorkflow(createGlobals())
            await waitForExpect(async () => {
                expect((await queryCyclotronJobs()).map((j: any) => j.status)).toEqual(['running'])
            }, 5000)

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'wakeup_event' })])
            openGate()

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        describe('pending wakes recorded on the job row', () => {
            const match = { kind: 'match', eventName: 'wakeup_event', eventUuid: 'event-1' }

            const parkOutOfReach = async (): Promise<string> => {
                await createWaitUntilWorkflow({
                    condition: { filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters },
                    events: [eventNameFilter('wakeup_event')],
                    max_wait_duration: '5m',
                })
                await triggerWorkflow(createGlobals())
                await expectParked()
                const [job] = await queryCyclotronJobs()
                await cyclotronPool.query(`UPDATE cyclotron_jobs SET queue_name = 'out_of_reach' WHERE id = $1`, [
                    job.id,
                ])
                return job.id
            }
            const record = (id: string, wake: Record<string, string>): Promise<void> =>
                (matcher as any).recordPendingWakes([{ id, wakes: { wait_condition: wake } }])
            const rowOf = async (id: string): Promise<{ due: boolean; pending_wake: any }> =>
                (
                    await cyclotronPool.query(
                        `SELECT scheduled <= now() AS due, pending_wake FROM cyclotron_jobs WHERE id = $1`,
                        [id]
                    )
                ).rows[0]

            it.each([
                ['wakes a run that parked on its wait before the match landed', false, true],
                ['keeps a wait that is retrying a failed cohort lookup on its backoff', true, false],
            ])('%s', async (_name, cohortRetry, due) => {
                const id = await parkOutOfReach()
                if (cohortRetry) {
                    await cyclotronPool.query(
                        `UPDATE cyclotron_jobs SET state = convert_to(jsonb_set(convert_from(state, 'UTF8')::jsonb,
                             '{state,currentAction,cohortLookupAttempts}', '1')::text, 'UTF8') WHERE id = $1`,
                        [id]
                    )
                }

                await record(id, match)

                const row = await rowOf(id)
                expect(row.due).toBe(due)
                expect(row.pending_wake.wait_condition).toMatchObject(match)
            })

            it.each([
                ['__proto__', match],
                ['constructor', { kind: 'recheck' }],
            ])('records a wake for a step whose id is %s', async (stepId, wake) => {
                const id = await parkOutOfReach()
                await cyclotronPool.query(`UPDATE cyclotron_jobs SET action_id = $2 WHERE id = $1`, [id, stepId])

                await (matcher as any).recordPendingWakes([
                    { id, wakes: parseJSON(`{"${stepId}": ${JSON.stringify(wake)}}`) },
                ])

                const row = await rowOf(id)
                expect(row.due).toBe(true)
                expect(Object.keys(row.pending_wake)).toEqual([stepId])
                expect(row.pending_wake[stepId]).toMatchObject(wake)
            })

            it.each([
                ['while the run is parked', false],
                ['after the run parked again with the match still unapplied', true],
            ])('keeps a recorded match when a re-check for the same step follows %s', async (_name, reparked) => {
                const id = await parkOutOfReach()

                await record(id, match)
                if (reparked) {
                    await cyclotronPool.query(
                        `UPDATE cyclotron_jobs SET last_transition = clock_timestamp() WHERE id = $1`,
                        [id]
                    )
                }
                await record(id, { kind: 'recheck' })

                expect((await rowOf(id)).pending_wake.wait_condition).toMatchObject(match)
            })

            it.each([
                ['as its first event', { ...match, eventUuid: 'event-2' }],
                [
                    'behind a repeat of the recorded event',
                    { ...match, next: { eventName: 'wakeup_event', eventUuid: 'event-2' } },
                ],
            ])('keeps a later match that arrives %s next to a recorded one', async (_name, later) => {
                const id = await parkOutOfReach()

                await record(id, match)
                await (matcher as any).recordPendingWakes([{ id, wakes: { wait_condition: later } }])

                expect((await rowOf(id)).pending_wake.wait_condition).toMatchObject({
                    ...match,
                    next: { eventName: 'wakeup_event', eventUuid: 'event-2' },
                })
            })

            it('records a match whose event name contains a NUL byte', async () => {
                const id = await parkOutOfReach()

                await record(id, { ...match, eventName: 'wakeup\u0000event' })

                expect((await rowOf(id)).pending_wake.wait_condition.eventName).toBe('wakeup\uFFFDevent')
            })

            it('does not rewrite the row when the same wake arrives again', async () => {
                const id = await parkOutOfReach()
                await record(id, match)
                const first = (await rowOf(id)).pending_wake.wait_condition.at

                await record(id, match)

                expect((await rowOf(id)).pending_wake.wait_condition.at).toBe(first)
            })
        })

        it('wakes a parked job whose wait entry is action-based (events empty, actions + bytecode set)', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters },
                events: [actionFilter('action_wakeup_event', 3)],
                max_wait_duration: '5m',
            })
            await triggerWorkflow(createGlobals())
            await expectParked()

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'action_wakeup_event' })])

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('wakes a parked job when a later event satisfies the property condition', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters },
                max_wait_duration: '5m',
            })
            await triggerWorkflow(createGlobals({ event: 'custom_trigger', properties: {} }))
            await expectParked()

            await matcher.processBatch([
                createGlobals({
                    uuid: new UUIDT().toString(),
                    event: '$pageview',
                    properties: { $current_url: 'https://posthog.com' },
                }),
            ])

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('takes the timeout branch when neither events nor the condition match before max_wait', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters },
                events: [eventNameFilter('never_fires')],
                max_wait_duration: '0.5s',
            })
            await triggerWorkflow(createGlobals())

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'some_other_event' })])

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 15000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/timed-out', expect.anything())
        })

        it('leaves the job parked when an event matches neither the events nor the condition', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters },
                events: [eventNameFilter('wakeup_event')],
                max_wait_duration: '5m',
            })
            await triggerWorkflow(createGlobals())
            await expectParked()

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'some_other_event' })])

            const jobs = await queryCyclotronJobs()
            expect(jobs.every((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
            expect(mockFetch).not.toHaveBeenCalled()
        })

        it('does not wake on a completely empty "events to wait for" entry (always-true bytecode)', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters },
                events: [emptyEventFilter()],
                max_wait_duration: '5m',
            })
            await triggerWorkflow(createGlobals())
            await expectParked()

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'some_unrelated_event' })])

            const jobs = await queryCyclotronJobs()
            expect(jobs.every((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
            expect(mockFetch).not.toHaveBeenCalled()
        })

        it('does not fire on entry for an empty property condition; takes the timeout branch', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: emptyConditionFilters() },
                max_wait_duration: '0.5s',
            })
            await triggerWorkflow(createGlobals())

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 15000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/timed-out', expect.anything())
        })

        it('does not fire on entry when an empty condition coexists with a real events entry; still wakes on the event', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: emptyConditionFilters() },
                events: [eventNameFilter('wakeup_event')],
                max_wait_duration: '5m',
            })
            await triggerWorkflow(createGlobals())
            await expectParked()

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'wakeup_event' })])

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('does not collapse a delay before a wait when the wait event fires during the delay', async () => {
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    delay: { type: 'delay', config: { delay_duration: '5m' } },
                    wait_condition: {
                        type: 'wait_until_condition',
                        config: {
                            events: [eventNameFilter('wakeup_event')],
                            condition: { filters: null },
                            max_wait_duration: '5m',
                        },
                    },
                    function_matched: fetchAction('https://example.com/matched'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'delay', type: 'continue' },
                    { from: 'delay', to: 'wait_condition', type: 'continue' },
                    { from: 'wait_condition', to: 'function_matched', type: 'branch', index: 0 },
                    { from: 'wait_condition', to: 'exit', type: 'continue' },
                    { from: 'function_matched', to: 'exit', type: 'continue' },
                ],
            })
            await triggerWorkflow(createGlobals())
            await expectParked()

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'wakeup_event' })])

            const jobs = await queryCyclotronJobs()
            expect(jobs.every((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
            expect(mockFetch).not.toHaveBeenCalled()
        })

        it('does not run the next step early when a conversion event fires during a delay', async () => {
            await createWorkflowFlow(
                {
                    actions: {
                        trigger: trigger(),
                        delay: { type: 'delay', config: { delay_duration: '5m' } },
                        after_delay: fetchAction('https://example.com/after-delay'),
                        exit: exitAction(),
                    },
                    edges: [
                        { from: 'trigger', to: 'delay', type: 'continue' },
                        { from: 'delay', to: 'after_delay', type: 'continue' },
                        { from: 'after_delay', to: 'exit', type: 'continue' },
                    ],
                },
                {
                    exitCondition: 'exit_only_at_end',
                    conversion: {
                        filters: [],
                        bytecode: [],
                        events: [eventNameFilter('conversion_event')],
                    } as any,
                }
            )
            await triggerWorkflow(createGlobals())
            await expectParked()

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'conversion_event' })])

            const jobs = await queryCyclotronJobs()
            expect(jobs.every((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
            expect(mockFetch).not.toHaveBeenCalled()
        })

        it('exits the workflow when an exit_on_conversion goal fires during a delay', async () => {
            await createWorkflowFlow(
                {
                    actions: {
                        trigger: trigger(),
                        delay: { type: 'delay', config: { delay_duration: '5m' } },
                        after_delay: fetchAction('https://example.com/after-delay'),
                        exit: exitAction(),
                    },
                    edges: [
                        { from: 'trigger', to: 'delay', type: 'continue' },
                        { from: 'delay', to: 'after_delay', type: 'continue' },
                        { from: 'after_delay', to: 'exit', type: 'continue' },
                    ],
                },
                {
                    exitCondition: 'exit_on_conversion',
                    conversion: {
                        filters: [],
                        bytecode: [],
                        events: [eventNameFilter('conversion_event')],
                    } as any,
                }
            )
            await triggerWorkflow(createGlobals())
            await expectParked()

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'conversion_event' })])

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.some((j: any) => ['completed', 'failed', 'canceled'].includes(j.status))).toBe(true)
            }, 10000)
            expect(mockFetch).not.toHaveBeenCalled()
        })

        it('wakes a parked condition wait on a person-property change with no analytics event', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: personPropertyConditionFilters('plan', 'enterprise') },
                max_wait_duration: '5m',
            })
            mockPersonRepo.fetchPersonsByDistinctIds.mockResolvedValue([
                {
                    id: '1',
                    uuid: 'uuid',
                    team_id: team.id,
                    properties: { email: 'test@posthog.com' },
                    created_at: DateTime.utc(),
                    version: 1,
                    is_identified: true,
                    is_user_id: null,
                    last_seen_at: null,
                    distinct_id: 'distinct_id',
                },
            ])
            await triggerWorkflow(createGlobals())
            await expectParked()

            const personMessage = {
                value: Buffer.from(
                    JSON.stringify({
                        id: 'uuid',
                        team_id: team.id,
                        properties: JSON.stringify({ email: 'test@posthog.com', plan: 'enterprise' }),
                        is_deleted: 0,
                        is_identified: 1,
                        created_at: '2024-09-03 09:00:00.000',
                        timestamp: '2024-09-03 09:00:00.000',
                        version: 2,
                    })
                ),
            }
            const personGlobals = await matcher._parsePersonBatch([personMessage as any])
            await matcher.processBatch(personGlobals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('wakes a HogQL event-name wait condition via the events stream', async () => {
            await createWaitUntilWorkflow({
                condition: {
                    filters: {
                        bytecode: ['_H', 1, 32, 'billing_added', 32, 'event', 1, 1, 11],
                        properties: [{ type: 'hogql', key: "event = 'billing_added'" }],
                    },
                },
                max_wait_duration: '5m',
            })
            await triggerWorkflow(createGlobals({ event: 'custom_trigger', properties: {} }))
            await expectParked()
            await matcher.processBatch([
                createGlobals({ uuid: new UUIDT().toString(), event: 'billing_added', properties: {} }),
            ])
            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('wakes a HogQL event+property wait condition only on the matching event and property', async () => {
            await createWaitUntilWorkflow({
                condition: {
                    filters: {
                        bytecode: [
                            '_H',
                            1,
                            32,
                            'cal_booking',
                            32,
                            'event',
                            1,
                            1,
                            11,
                            32,
                            'BOOKING_CREATED',
                            32,
                            'trigger_event',
                            32,
                            'properties',
                            1,
                            2,
                            11,
                            3,
                            2,
                        ],
                        properties: [
                            {
                                type: 'hogql',
                                key: "event = 'cal_booking' and properties.trigger_event = 'BOOKING_CREATED'",
                            },
                        ],
                    },
                },
                max_wait_duration: '5m',
            })
            await triggerWorkflow(createGlobals({ event: 'custom_trigger', properties: {} }))
            await expectParked()
            await matcher.processBatch([
                createGlobals({
                    uuid: new UUIDT().toString(),
                    event: 'cal_booking',
                    properties: { trigger_event: 'OTHER' },
                }),
            ])
            const jobs = await queryCyclotronJobs()
            expect(jobs.every((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
            expect(mockFetch).not.toHaveBeenCalled()
            await matcher.processBatch([
                createGlobals({
                    uuid: new UUIDT().toString(),
                    event: 'cal_booking',
                    properties: { trigger_event: 'BOOKING_CREATED' },
                }),
            ])
            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('wakes a HogQL dynamic-key person-property wait condition via the person stream', async () => {
            await createWaitUntilWorkflow({
                condition: {
                    filters: {
                        bytecode: [
                            '_H',
                            1,
                            32,
                            'active',
                            32,
                            'properties',
                            32,
                            'person',
                            1,
                            2,
                            32,
                            'shop_id',
                            32,
                            'properties',
                            32,
                            'person',
                            1,
                            3,
                            2,
                            'toString',
                            1,
                            32,
                            '_billing_status',
                            2,
                            'concat',
                            2,
                            45,
                            11,
                        ],
                        properties: [
                            {
                                type: 'hogql',
                                key: "person.properties[concat(toString(person.properties.shop_id), '_billing_status')] = 'active'",
                            },
                        ],
                    },
                },
                max_wait_duration: '5m',
            })
            mockPersonRepo.fetchPersonsByDistinctIds.mockResolvedValue([
                {
                    id: '1',
                    uuid: 'uuid',
                    team_id: team.id,
                    properties: { shop_id: '42' },
                    created_at: DateTime.utc(),
                    version: 1,
                    is_identified: true,
                    is_user_id: null,
                    last_seen_at: null,
                    distinct_id: 'distinct_id',
                },
            ])
            await triggerWorkflow(createGlobals())
            await expectParked()
            const personMessage = {
                value: Buffer.from(
                    JSON.stringify({
                        id: 'uuid',
                        team_id: team.id,
                        properties: JSON.stringify({ shop_id: '42', '42_billing_status': 'active' }),
                        is_deleted: 0,
                        is_identified: 1,
                        created_at: '2024-09-03 09:00:00.000',
                        timestamp: '2024-09-03 09:00:00.000',
                        version: 2,
                    })
                ),
            }
            const personGlobals = await matcher._parsePersonBatch([personMessage as any])
            await matcher.processBatch(personGlobals)
            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        const anonPersonRow = (): any => ({
            id: '1',
            uuid: 'old-uuid',
            team_id: team.id,
            properties: { email: 'test@posthog.com' },
            created_at: DateTime.utc(),
            version: 1,
            is_identified: true,
            is_user_id: null,
            last_seen_at: null,
            distinct_id: 'distinct_id',
        })
        const distinctIdMoveMessage = (overrides: Record<string, any> = {}): any => ({
            value: Buffer.from(
                JSON.stringify({
                    team_id: team.id,
                    distinct_id: 'distinct_id',
                    person_id: 'new-uuid',
                    version: 2,
                    is_deleted: 0,
                    ...overrides,
                })
            ),
        })
        const survivorPersonRow = (): any => ({
            id: '2',
            uuid: 'new-uuid',
            team_id: team.id,
            properties: { email: 'test@posthog.com', plan: 'enterprise' },
            created_at: DateTime.utc(),
            version: 2,
            is_identified: true,
            is_user_id: null,
            last_seen_at: null,
        })

        it('re-keys a wait onto the survivor after a merge repoints its distinct_id, so the survivor wakes it', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: personPropertyConditionFilters('plan', 'enterprise') },
                max_wait_duration: '5m',
            })
            mockPersonRepo.fetchPersonsByDistinctIds.mockResolvedValue([anonPersonRow()])
            await triggerWorkflow(createGlobals())
            await expectParked()

            mockPersonRepo.fetchPersonsByPersonIds.mockResolvedValue([survivorPersonRow()])
            await matcher.processMoveBatch(matcher._parsePersonDistinctIdBatch([distinctIdMoveMessage() as any]))

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('re-checks a wait whose distinct_id was merged while a slow step in the same batch held the run', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: personPropertyConditionFilters('plan', 'enterprise') },
                max_wait_duration: '5m',
            })
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    function_slow: fetchAction('https://example.com/slow'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'function_slow', type: 'continue' },
                    { from: 'function_slow', to: 'exit', type: 'continue' },
                ],
            })
            let merged = false
            mockPersonRepo.fetchPersonsByDistinctIds.mockImplementation(() =>
                Promise.resolve([merged ? { ...survivorPersonRow(), distinct_id: 'distinct_id' } : anonPersonRow()])
            )
            let openGate!: () => void
            const gate = new Promise<void>((resolve) => (openGate = resolve))
            const okResponse = mockFetch.getMockImplementation()!
            mockFetch.mockImplementation(async (...args: Parameters<typeof okResponse>) => {
                if (args[0] === 'https://example.com/slow') {
                    await gate
                }
                return okResponse(...args)
            })

            await triggerWorkflow(createGlobals())
            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledWith('https://example.com/slow', expect.anything())
            }, 5000)
            expect((await queryCyclotronJobs()).map((j: any) => j.status)).toEqual(['running', 'running'])

            merged = true
            await matcher.processMoveBatch(matcher._parsePersonDistinctIdBatch([distinctIdMoveMessage() as any]))
            openGate()

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
            }, 10000)
        })

        it('anchors and wakes a wait that parked before its distinct_id had a person', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: personPropertyConditionFilters('plan', 'enterprise') },
                max_wait_duration: '5m',
            })
            mockPersonRepo.fetchPersonsByDistinctIds.mockResolvedValue([])
            await triggerWorkflow(createGlobals())
            await expectParked()

            const parked = await cyclotronPool.query(
                `SELECT person_id FROM cyclotron_jobs WHERE ${statusColumn} = 'available'`
            )
            expect(parked.rows).toHaveLength(1)
            expect(parked.rows[0].person_id).toBeNull()

            mockPersonRepo.fetchPersonsByPersonIds.mockResolvedValue([survivorPersonRow()])
            await matcher.processMoveBatch(
                matcher._parsePersonDistinctIdBatch([distinctIdMoveMessage({ version: 0 }) as any])
            )

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('anchors a wait whose condition is still false, so a later person update can wake it', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: personPropertyConditionFilters('plan', 'enterprise') },
                max_wait_duration: '5m',
            })
            mockPersonRepo.fetchPersonsByDistinctIds.mockResolvedValue([])
            await triggerWorkflow(createGlobals())
            await expectParked()

            const beforeFill = await cyclotronPool.query(
                `SELECT person_id FROM cyclotron_jobs WHERE ${statusColumn} = 'available'`
            )
            expect(beforeFill.rows[0].person_id).toBeNull()

            const personWithoutPlan = { ...survivorPersonRow(), properties: { email: 'test@posthog.com' } }
            mockPersonRepo.fetchPersonsByPersonIds.mockResolvedValue([personWithoutPlan])
            await matcher.processMoveBatch(
                matcher._parsePersonDistinctIdBatch([distinctIdMoveMessage({ version: 0 }) as any])
            )

            await waitForExpect(async () => {
                const afterFill = await cyclotronPool.query(
                    `SELECT person_id FROM cyclotron_jobs WHERE ${statusColumn} = 'available'`
                )
                expect(afterFill.rows).toHaveLength(1)
                expect(afterFill.rows[0].person_id).toBe('new-uuid')
            }, 10000)
            expect(mockFetch).not.toHaveBeenCalled()

            const personMessage = {
                value: Buffer.from(
                    JSON.stringify({
                        id: 'new-uuid',
                        team_id: team.id,
                        properties: JSON.stringify({ email: 'test@posthog.com', plan: 'enterprise' }),
                        is_deleted: 0,
                        is_identified: 1,
                        created_at: '2024-09-03 09:00:00.000',
                        timestamp: '2024-09-03 09:00:00.000',
                        version: 3,
                    })
                ),
            }
            mockPersonRepo.fetchPersonsByPersonIds.mockResolvedValue([survivorPersonRow()])
            await matcher.processBatch(await matcher._parsePersonBatch([personMessage as any]))

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('wakes a parked wait from a cdp_internal_events signal with no analytics event', async () => {
            await createWaitUntilWorkflow({
                condition: { filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters },
                events: [eventNameFilter('$insight_alert_firing')],
                max_wait_duration: '5m',
            })
            await triggerWorkflow(createGlobals())
            await expectParked()

            const internalEventMessage = {
                value: Buffer.from(
                    JSON.stringify({
                        team_id: team.id,
                        event: {
                            uuid: new UUIDT().toString(),
                            event: '$insight_alert_firing',
                            distinct_id: 'distinct_id',
                            properties: {},
                            timestamp: '2024-09-03T09:00:00Z',
                        },
                    })
                ),
            }
            const internalGlobals = await matcher._parseInternalEventsBatch([internalEventMessage as any])
            await matcher.processBatch(internalGlobals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/condition-matched', expect.anything())
        })

        it('counts an event-based conversion exactly once per run even when the event fires repeatedly', async () => {
            await createWorkflowFlow(
                {
                    actions: {
                        trigger: trigger(),
                        delay: { type: 'delay', config: { delay_duration: '5m' } },
                        after_delay: fetchAction('https://example.com/after-delay'),
                        exit: exitAction(),
                    },
                    edges: [
                        { from: 'trigger', to: 'delay', type: 'continue' },
                        { from: 'delay', to: 'after_delay', type: 'continue' },
                        { from: 'after_delay', to: 'exit', type: 'continue' },
                    ],
                },
                {
                    exitCondition: 'exit_only_at_end',
                    conversion: {
                        filters: [],
                        bytecode: [],
                        events: [eventNameFilter('conversion_event')],
                    } as any,
                }
            )
            await triggerWorkflow(createGlobals())
            await expectParked()

            const conversionCount = (): number =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow')
                    .filter((m: any) => m.value.metric_name === 'conversion')
                    .reduce((sum: number, m: any) => sum + m.value.count, 0)

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'conversion_event' })])
            await waitForExpect(() => {
                expect(conversionCount()).toBe(1)
            }, 5000)

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'conversion_event' })])
            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'conversion_event' })])
            expect(conversionCount()).toBe(1)

            const jobs = await queryCyclotronJobs()
            expect(jobs.every((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
            expect(mockFetch).not.toHaveBeenCalled()
        })

        it('counts a conversion whose goal expired while its event was held, but not one that arrived after', async () => {
            await createWorkflowFlow(
                {
                    actions: {
                        trigger: trigger(),
                        delay: { type: 'delay', config: { delay_duration: '5m' } },
                        exit: exitAction(),
                    },
                    edges: [
                        { from: 'trigger', to: 'delay', type: 'continue' },
                        { from: 'delay', to: 'exit', type: 'continue' },
                    ],
                },
                {
                    exitCondition: 'exit_only_at_end',
                    conversion: { filters: [], bytecode: [], events: [eventNameFilter('conversion_event')] } as any,
                }
            )
            await triggerWorkflow(createGlobals())
            await expectParked()
            const expiredAt = new Date(Date.now() - 60_000)
            await cyclotronPool.query('UPDATE conversion_watchers SET expires_at = $1', [expiredAt])
            const conversionCount = (): number =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow' && m.value.metric_name === 'conversion')
                    .reduce((sum: number, m: any) => sum + m.value.count, 0)

            await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'conversion_event' })])
            expect(conversionCount()).toBe(0)

            await matcher.processBatch(
                [createGlobals({ uuid: new UUIDT().toString(), event: 'conversion_event' })],
                'events',
                () => new Date(expiredAt.getTime() - 1000)
            )
            await waitForExpect(() => {
                expect(conversionCount()).toBe(1)
            }, 5000)
        })

        it('counts a conversion on the goal a run enrolled with after the flow changed goal, with lookups gated on every goal the flow has had', async () => {
            const flow = await createWorkflowFlow(
                {
                    actions: { trigger: trigger(), exit: exitAction() },
                    edges: [{ from: 'trigger', to: 'exit', type: 'continue' }],
                },
                {
                    exitCondition: 'exit_only_at_end',
                    conversion: { filters: [], bytecode: [], events: [eventNameFilter('old_goal')] } as any,
                }
            )
            await triggerWorkflow(createGlobals())
            await waitForExpect(async () => {
                const rows = await cyclotronPool.query('SELECT 1 FROM conversion_watchers WHERE function_id = $1', [
                    flow.id,
                ])
                expect(rows.rows).toHaveLength(1)
                expect((await queryCyclotronJobs()).map((j: any) => j.status)).toEqual(['completed'])
            }, 5000)
            const newConversion = { filters: [], bytecode: [], events: [eventNameFilter('new_goal')] }
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET conversion = $1 WHERE id = $2`,
                [JSON.stringify(newConversion), flow.id],
                'editHogFlowGoal'
            )
            const recordGoal = (eventName: string, lastLiveAt: string): Promise<unknown> =>
                hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `INSERT INTO workflows_hogflowconversiongoal
                         (id, team_id, hog_flow_id, goal_hash, goal, event_names, created_at, last_live_at)
                     VALUES (gen_random_uuid(), $1, $2, md5($3::text), $3::jsonb, $4::jsonb, NOW(), NOW() - $5::interval)`,
                    [
                        flow.team_id,
                        flow.id,
                        JSON.stringify({ events: [eventNameBytecode(eventName)] }),
                        JSON.stringify([eventName]),
                        lastLiveAt,
                    ],
                    'recordHogFlowGoal'
                )
            await recordGoal('new_goal', '0 seconds')
            const gated = new CdpHogflowSubscriptionMatcherConsumer(
                { ...hub, CDP_HOGFLOW_SUBSCRIPTION_MATCHER_PINNED_GOALS: 'on' },
                deps
            )
            await (gated as any).refreshWatcherState()
            await recordGoal('old_goal', '30 days')
            await (gated as any).refreshWatcherState()
            const conversionCount = (): number =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter(
                        (m: any) =>
                            m.value.app_source === 'hog_flow' &&
                            m.value.metric_name === 'conversion' &&
                            m.value.app_source_id === flow.id
                    )
                    .reduce((sum: number, m: any) => sum + m.value.count, 0)

            try {
                await gated.processBatch([createGlobals({ event: 'new_goal' }), createGlobals({ event: 'unrelated' })])
                expect(conversionCount()).toBe(0)
                await gated.processBatch([createGlobals({ event: 'old_goal' })])

                await waitForExpect(() => {
                    expect(conversionCount()).toBe(1)
                }, 5000)
                const watchers = await cyclotronPool.query(
                    'SELECT count(*)::int AS n FROM conversion_watchers WHERE function_id = $1',
                    [flow.id]
                )
                expect(watchers.rows[0].n).toBe(0)
            } finally {
                await gated.stop().catch(() => {})
            }
        })
    })

    describe('wait_until_time_window: window in the future', () => {
        beforeEach(async () => {
            const now = DateTime.utc()
            const windowStart = now.plus({ minutes: 10 }).toFormat('HH:mm')
            const windowEnd = now.plus({ minutes: 20 }).toFormat('HH:mm')
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    wait_window: {
                        type: 'wait_until_time_window',
                        config: { timezone: 'UTC', day: 'any', time: [windowStart, windowEnd] },
                    },
                    function_1: fetchAction('https://example.com/after-time-window'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'wait_window', type: 'continue' },
                    { from: 'wait_window', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
            globals = createGlobals()
        })

        it('parks until the window opens and does not advance early on a premature resume', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                const rescheduled = jobs.filter(
                    (j: any) => j.status === 'available' && new Date(j.scheduled) > new Date()
                )
                expect(rescheduled.length).toBe(1)
            }, 5000)
            expect(mockFetch).not.toHaveBeenCalled()

            await cyclotronPool.query(`UPDATE cyclotron_jobs SET scheduled = NOW() WHERE ${statusColumn} = 'available'`)
            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.some((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
            }, 10000)
            expect(mockFetch).not.toHaveBeenCalled()
        })
    })

    describe('wait_until_time_window: window currently open', () => {
        it('advances through the window and runs the next step', async () => {
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    wait_window: {
                        type: 'wait_until_time_window',
                        config: { timezone: 'UTC', day: 'any', time: 'any' },
                    },
                    function_1: fetchAction('https://example.com/window-open'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'wait_window', type: 'continue' },
                    { from: 'wait_window', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })

            await triggerWorkflow(createGlobals())

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)
            expect(mockFetch).toHaveBeenCalledWith('https://example.com/window-open', expect.anything())
        })
    })

    describe('fetch failure with retries', () => {
        beforeEach(async () => {
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    function_1: fetchAction('https://example.com/failing-endpoint'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })

            mockFetch.mockResolvedValue({
                status: 500,
                headers: {},
                json: () => Promise.resolve({ error: 'Server error' }),
                text: () => Promise.resolve(JSON.stringify({ error: 'Server error' })),
                dump: () => Promise.resolve(),
            })

            globals = createGlobals()
        })

        it('should retry the fetch and eventually complete with error', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch.mock.calls.length).toBeGreaterThanOrEqual(2)
            }, 15000)

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                const terminal = jobs.filter(
                    (j: any) => j.status === 'completed' || j.status === 'failed' || j.status === 'canceled'
                )
                expect(terminal.length).toBeGreaterThanOrEqual(1)
            }, 5000)
        })
    })

    describe('person data survives v2 round-trip', () => {
        beforeEach(async () => {
            const person: InternalPersonWithDistinctId = {
                id: '1',
                uuid: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7e1',
                team_id: team.id,
                properties: { email: 'test@example.com', name: 'Test User', plan: 'enterprise' },
                created_at: DateTime.utc(),
                version: 1,
                is_identified: true,
                is_user_id: null,
                last_seen_at: null,
                distinct_id: 'test-distinct-id',
            }
            mockPersonRepo.fetchPersonsByDistinctIds.mockResolvedValue([person])

            await insertHogFunctionTemplate(hub.postgres, {
                id: 'template-workflows-e2e-person',
                name: 'Workflows E2E Person',
                code: `fetch(inputs.url, { 'method': 'POST', 'body': inputs.body });`,
                inputs_schema: [
                    { key: 'url', type: 'string', required: true },
                    { key: 'body', type: 'string', required: true },
                ],
            })

            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    function_1: {
                        type: 'function',
                        config: {
                            template_id: 'template-workflows-e2e-person',
                            inputs: {
                                url: { value: 'https://example.com/person-test' },
                                body: {
                                    value: '{person.properties.email}',
                                    bytecode: ['_H', 1, 32, 'email', 32, 'properties', 32, 'person', 1, 3, 38],
                                },
                            },
                        },
                    },
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })

            globals = createGlobals({ distinct_id: 'test-distinct-id' })
        })

        it('should load person and pass properties to function action', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)

            expect(mockFetch).toHaveBeenCalledWith(
                'https://example.com/person-test',
                expect.objectContaining({
                    body: 'test@example.com',
                    method: 'POST',
                })
            )
        })
    })

    describe('batch workflow: event.distinct_id resolved at the worker', () => {
        const personUuid = 'aaaaaaaa-1111-1111-1111-111111111111'
        const personDistinctId = 'batch-person-distinct-id'
        let hogFlow: HogFlow

        beforeEach(async () => {
            const person = {
                id: '2',
                uuid: personUuid,
                team_id: team.id,
                properties: { email: 'batch@example.com', plan: 'enterprise' },
                created_at: DateTime.utc(),
                version: 1,
                is_identified: true,
                is_user_id: null,
                last_seen_at: null,
            }
            mockPersonRepo.fetchPersonsByDistinctIds.mockResolvedValue([{ ...person, distinct_id: personDistinctId }])
            mockPersonRepo.fetchPersonsByPersonIds.mockResolvedValue([person])
            mockPersonRepo.fetchDistinctIdsForPersons.mockResolvedValue({
                [person.id]: [personDistinctId],
            })

            await insertHogFunctionTemplate(hub.postgres, {
                id: 'template-workflows-e2e-batch-distinct-id',
                name: 'Workflows E2E Batch Distinct Id',
                code: `fetch(inputs.url, { 'method': 'POST', 'body': inputs.distinct_id });`,
                inputs_schema: [
                    { key: 'url', type: 'string', required: true },
                    { key: 'distinct_id', type: 'string', required: true },
                ],
            })

            hogFlow = await createWorkflowFlow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: {
                            type: 'batch',
                            filters: { properties: [{ key: 'plan', value: 'enterprise', type: 'person' }] },
                        },
                    },
                    function_1: {
                        type: 'function',
                        config: {
                            template_id: 'template-workflows-e2e-batch-distinct-id',
                            inputs: {
                                url: { value: 'https://example.com/batch-distinct-id' },
                                distinct_id: {
                                    value: '{event.distinct_id}',
                                    bytecode: ['_H', 1, 32, 'distinct_id', 32, 'event', 1, 2, 38],
                                },
                            },
                        },
                    },
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
        })

        it("backfills {event.distinct_id} from the person's distinct_id at dequeue", async () => {
            await triggerBatchWorkflow(hogFlow, personUuid)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 5000)

            expect(mockFetch).toHaveBeenCalledWith(
                'https://example.com/batch-distinct-id',
                expect.objectContaining({
                    body: personDistinctId,
                    method: 'POST',
                })
            )
        })

        it('does NOT call fetchDistinctIdsForPersons for event-triggered invocations', async () => {
            await insertHogFunctionTemplate(hub.postgres, {
                id: 'template-workflows-e2e-event-no-extra-rpc',
                name: 'Workflows E2E Event No Extra RPC',
                code: `fetch(inputs.url, { 'method': 'POST' });`,
                inputs_schema: [{ key: 'url', type: 'string', required: true }],
            })
            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    function_1: fetchAction('https://example.com/event-trigger-no-extra-rpc'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })

            mockPersonRepo.fetchDistinctIdsForPersons.mockClear()

            await triggerWorkflow(createGlobals({ distinct_id: personDistinctId }))

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalled()
            }, 5000)

            expect(mockPersonRepo.fetchDistinctIdsForPersons).not.toHaveBeenCalled()
        })
    })

    describe('data warehouse table trigger workflow', () => {
        const TABLE_NAME = 'postgres.orders'

        const dwhTrigger = (tableName: string) =>
            ({
                type: 'trigger' as const,
                config: {
                    type: 'data-warehouse-table',
                    table_name: tableName,
                    filters: { properties: [], bytecode: ['_h', 29] },
                },
            }) as any

        beforeEach(async () => {
            await createWorkflow({
                actions: {
                    trigger: dwhTrigger(TABLE_NAME),
                    function_1: fetchAction('https://example.com/warehouse-row'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'exit', type: 'continue' },
                ],
            })
        })

        it('runs the workflow end-to-end when a row syncs into the matching table', async () => {
            await triggerDwhWorkflow(createDwhGlobals(TABLE_NAME, { order_id: 42 }))

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)

            expect(mockFetch).toHaveBeenCalledWith(
                'https://example.com/warehouse-row',
                expect.objectContaining({ method: 'POST' })
            )
        })

        it('does not run the workflow when the synced row belongs to a different table', async () => {
            await triggerDwhWorkflow(createDwhGlobals('postgres.other_table', { order_id: 1 }))

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs).toHaveLength(0)
            }, 3000)

            expect(mockFetch).not.toHaveBeenCalled()
        })

        it('does not look up a person for warehouse rows (no synthetic distinct_id resolution)', async () => {
            const personSpy = jest.spyOn((hogflowWorker as any).personsManager, 'getCyclotronPerson')

            await triggerDwhWorkflow(createDwhGlobals(TABLE_NAME, { order_id: 7 }))

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)

            expect(personSpy).not.toHaveBeenCalled()
        })
    })

    describe('posthog_ticket_tags input resolves templated values per element', () => {
        beforeEach(async () => {
            await insertHogFunctionTemplate(hub.postgres, {
                id: 'template-workflows-e2e-tags',
                name: 'Workflows E2E Tags',
                code: `fetch(inputs.url, { 'method': 'POST', 'body': jsonStringify(inputs.tags) });`,
                inputs_schema: [
                    { key: 'url', type: 'string', required: true },
                    { key: 'tags', type: 'posthog_ticket_tags', required: true },
                ],
            })

            const hogFlow = new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus('active')
                .withWorkflow({
                    actions: {
                        trigger: trigger(),
                        function_1: {
                            type: 'function',
                            config: {
                                template_id: 'template-workflows-e2e-tags',
                                inputs: {
                                    url: { value: 'https://example.com/tags' },
                                    tags: {
                                        value: ['zendesk/{variables.zendesk_ticketid}'],
                                        templating: 'hog',
                                        bytecode: [
                                            [
                                                '_H',
                                                1,
                                                32,
                                                'zendesk/',
                                                32,
                                                'zendesk_ticketid',
                                                32,
                                                'variables',
                                                1,
                                                2,
                                                2,
                                                'concat',
                                                2,
                                            ],
                                        ],
                                    },
                                },
                            },
                        },
                        exit: exitAction(),
                    },
                    edges: [
                        { from: 'trigger', to: 'function_1', type: 'continue' },
                        { from: 'function_1', to: 'exit', type: 'continue' },
                    ],
                })
                .build()
            hogFlow.variables = [
                { key: 'zendesk_ticketid', type: 'string', label: 'Zendesk ticket id', default: '12345' },
            ]
            await insertHogFlow(hub.postgres, hogFlow)

            globals = createGlobals()
        })

        it('resolves zendesk/{variables.zendesk_ticketid} per element', async () => {
            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)

            expect(mockFetch).toHaveBeenCalledWith(
                'https://example.com/tags',
                expect.objectContaining({
                    body: JSON.stringify(['zendesk/12345']),
                    method: 'POST',
                })
            )
        })
    })

    describe('create AI task action', () => {
        let flowId: string

        beforeEach(async () => {
            await insertHogFunctionTemplate(hub.postgres, {
                id: createTaskTemplate.id,
                name: createTaskTemplate.name,
                code: createTaskTemplate.code,
                inputs_schema: createTaskTemplate.inputs_schema,
            })

            const flow = await createWorkflowFlow({
                actions: {
                    trigger: trigger(),
                    function_1: {
                        type: 'function',
                        config: {
                            template_id: createTaskTemplate.id,
                            inputs: {
                                prompt: { value: 'Investigate the error spike' },
                                title: { value: 'Error spike' },
                                non_failure_status_codes: { value: [409] },
                            },
                        },
                        output_variable: { key: 'task' },
                    },
                    function_2: fetchAction('https://example.com/task-done'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'function_1', type: 'continue' },
                    { from: 'function_1', to: 'function_2', type: 'continue' },
                    { from: 'function_2', to: 'exit', type: 'continue' },
                ],
            })
            flowId = flow.id
            globals = createGlobals()
        })

        const runMetricNames = (): string[] =>
            mockProducerObserver
                .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                .filter((m: any) => m.value.app_source === 'hog_flow' && m.value.app_source_id === flowId)
                .map((m: any) => m.value.metric_name)

        it('creates the task through the real registered async function', async () => {
            mockFetch.mockResolvedValue({
                status: 201,
                headers: { 'Content-Type': 'application/json' },
                json: () => Promise.resolve({ id: 'task-1', run_id: 'run-1' }),
                text: () => Promise.resolve(JSON.stringify({ id: 'task-1', run_id: 'run-1' })),
                dump: () => Promise.resolve(),
            } as any)

            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(1)
            }, 10000)

            const [url, options] = mockFetch.mock.calls[0]
            expect(url).toEqual(`${hub.SITE_URL}/api/projects/${team.id}/workflow_tasks/`)
            expect(options.method).toEqual('POST')

            expect(parseJSON(options.body)).toEqual({
                prompt: 'Investigate the error spike',
                title: 'Error spike',
                event: expect.objectContaining({
                    event: '$pageview',
                    uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
                }),
                idempotency_key: expect.stringMatching(/^[0-9a-f-]{36}:function_1:0$/),
            })

            const token = (options.headers['Authorization'] as string).replace('Bearer ', '')
            // nosemgrep: javascript.jsonwebtoken.security.jwt-hardcode.hardcoded-jwt-secret
            const claims = jsonwebtoken.verify(token, 'local-dev-tasks-create-jwt', {
                audience: 'posthog:tasks:create',
                algorithms: ['HS256'],
            }) as jsonwebtoken.JwtPayload
            expect(claims.team_id).toEqual(team.id)
            expect(claims.hog_flow_id).toEqual(flowId)

            let originKey = ''
            await waitForExpect(async () => {
                const { rows } = await cyclotronPool.query(`SELECT id, status, state FROM cyclotron_jobs`)
                expect(rows).toHaveLength(1)
                expect(rows[0].status).toEqual('available')
                const state = parseJSON(rows[0].state.toString('utf-8')).state
                expect(state.currentAction.awaitingResume.key).toEqual(`${rows[0].id}:function_1:0`)
                originKey = state.currentAction.awaitingResume.key
            }, 10000)
            expect(mockFetch).toHaveBeenCalledTimes(1)
            expect(runMetricNames()).not.toContain('failed')

            const matcher = new CdpHogflowSubscriptionMatcherConsumer({ ...hub }, deps)
            const { resumes } = matcher._splitStepResumes([
                {
                    value: Buffer.from(
                        JSON.stringify({
                            team_id: team.id,
                            event: {
                                uuid: 'a5c2d9e1-3f4b-4c8d-9e0f-1a2b3c4d5e6f',
                                event: '$workflow_step_resume',
                                distinct_id: `team_${team.id}`,
                                properties: {
                                    origin_key: originKey,
                                    status: 'completed',
                                    result: { run_id: 'run-1', final_message: 'Found the cause' },
                                },
                                timestamp: '2024-01-01T00:00:00Z',
                            },
                        })
                    ),
                } as any,
            ])
            await matcher.processStepResumes(resumes)

            await waitForExpect(() => {
                expect(mockFetch).toHaveBeenCalledTimes(2)
            }, 10000)
            expect(mockFetch.mock.calls[1][0]).toEqual('https://example.com/task-done')
            const logs = mockProducerObserver
                .getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)
                .map((m: any) => m.value.message as string)
            expect(logs).toContainEqual(expect.stringContaining('[Action:function_1] The task finished'))
            expect(runMetricNames()).not.toContain('failed')
        })

        it('fails the run when the task limit replies 409', async () => {
            mockFetch.mockResolvedValue({
                status: 409,
                headers: { 'Content-Type': 'application/json' },
                json: () => Promise.resolve({ detail: 'This workflow already has 5 tasks running' }),
                text: () => Promise.resolve(JSON.stringify({ detail: 'This workflow already has 5 tasks running' })),
                dump: () => Promise.resolve(),
            } as any)

            await triggerWorkflow(globals)

            await waitForExpect(() => {
                expect(runMetricNames()).toContain('failed')
            }, 10000)
            const taskCreates = mockFetch.mock.calls.filter(([url]) => (url as string).includes('/workflow_tasks/'))
            expect(taskCreates).toHaveLength(1)
        })
    })

    describe('heartbeat during long batches', () => {
        let janitor: CyclotronV2Janitor

        beforeEach(async () => {
            await hogflowWorker.stop()
            hub.CDP_CYCLOTRON_HEARTBEAT_INTERVAL_MS = 100
            hogflowWorker = new CdpCyclotronWorkerHogFlow(hub, deps, hogflowQueue)
            await hogflowWorker.start()

            janitor = new CyclotronV2Janitor({
                pool: { dbUrl: CYCLOTRON_NODE_DB_URL },
                stallTimeoutMs: 300,
                maxTouchCount: 2,
                cleanupGraceMs: 99_999_000,
                cleanupBatchSize: 100,
                cleanupIntervalMs: 60_000,
            })

            await createWorkflow({
                actions: {
                    trigger: trigger(),
                    slow_fetch: fetchAction('https://example.com/slow'),
                    exit: exitAction(),
                },
                edges: [
                    { from: 'trigger', to: 'slow_fetch', type: 'continue' },
                    { from: 'slow_fetch', to: 'exit', type: 'continue' },
                ],
            })
            globals = createGlobals()
        })

        afterEach(async () => {
            await janitor?.stop()
        })

        it('heartbeats keep janitor_touch_count at 0 during a slow batch', async () => {
            mockFetch.mockImplementation(
                () =>
                    new Promise((resolve) =>
                        setTimeout(
                            () =>
                                resolve({
                                    status: 200,
                                    headers: { 'Content-Type': 'application/json' },
                                    json: () => Promise.resolve({ ok: true }),
                                    text: () => Promise.resolve(JSON.stringify({ ok: true })),
                                    dump: () => Promise.resolve(),
                                }),
                            600
                        )
                    )
            )

            await triggerWorkflow(globals)

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.some((j) => j.status === 'running')).toBe(true)
            }, 5000)
            await new Promise((r) => setTimeout(r, 350))
            const midResult = await janitor.runOnce()
            expect(midResult.stalled).toBe(0)
            expect(midResult.poisoned).toBe(0)

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                expect(jobs.some((j) => j.status === 'completed')).toBe(true)
            }, 10000)

            const jobs = await queryCyclotronJobs()
            for (const row of jobs) {
                expect(row.janitor_touch_count).toBe(0)
            }
        })
    })
})

describe('Workflows E2E (email queue)', () => {
    jest.setTimeout(30000)

    let eventsConsumer: CdpEventsConsumer
    let hogflowWorker: CdpCyclotronWorkerHogFlow
    let emailWorker: CdpCyclotronWorkerEmail
    let matcher: CdpHogflowSubscriptionMatcherConsumer | undefined

    let hub: Hub
    let kafkaProducer: KafkaProducerWrapper
    let mockProducerObserver: KafkaProducerObserver
    let team: Team
    let cyclotronPool: Pool
    let deps: ReturnType<typeof createCdpConsumerDeps>

    beforeAll(() => {
        cyclotronPool = new Pool({ connectionString: CYCLOTRON_NODE_DB_URL })
    })

    afterAll(async () => {
        await cyclotronPool.end()
    })

    beforeEach(async () => {
        MockKafkaProducerWrapper.create = jest.fn((...args) => {
            return ActualKafkaProducerWrapper.create(...args)
        })

        await ensureKafkaTopics(TEST_KAFKA_TOPICS)
        await resetTestDatabase()
        await cyclotronPool.query('DELETE FROM cyclotron_jobs')

        hub = await createHub()
        hub.CDP_CYCLOTRON_BATCH_DELAY_MS = 50
        hub.SES_RATE_LIMITER_VALKEY_HOST = hub.CDP_REDIS_HOST || '127.0.0.1'
        if (hub.CDP_REDIS_PORT) {
            hub.SES_RATE_LIMITER_VALKEY_PORT = hub.CDP_REDIS_PORT
        }

        const nxdomain = () => Promise.reject(Object.assign(new Error('queryMx ENOTFOUND'), { code: 'ENOTFOUND' }))
        mockDnsResolveMx.mockImplementation((domain: string) =>
            domain.endsWith('.invalid') ? nxdomain() : Promise.resolve([{ exchange: 'mx.example.com', priority: 10 }])
        )
        mockDnsResolve4.mockImplementation((domain: string) =>
            domain.endsWith('.invalid') ? nxdomain() : Promise.resolve(['1.2.3.4'])
        )
        mockDnsResolve6.mockImplementation(() => Promise.resolve([]))

        kafkaProducer = await ActualKafkaProducerWrapper.create(hub.KAFKA_CLIENT_RACK)
        mockProducerObserver = new KafkaProducerObserver(kafkaProducer)

        team = await getFirstTeam(hub.postgres)
        mockProducerObserver.resetKafkaProducer()

        await insertIntegration(hub.postgres, team.id, {
            id: 1,
            kind: 'email',
            config: {
                email: 'sender@posthog.com',
                name: 'Test Sender',
                domain: 'posthog.com',
                verified: true,
                provider: 'maildev',
            },
        })

        await insertHogFunctionTemplate(hub.postgres, {
            id: 'template-workflows-e2e-email',
            name: 'Workflows E2E Email',
            code: `sendEmail(inputs.email)`,
            inputs_schema: [
                {
                    type: 'native_email',
                    key: 'email',
                    label: 'Email message',
                    integration: 'email',
                    required: true,
                    default: {
                        to: { email: '', name: '' },
                        from: { email: '', name: '' },
                        subject: '',
                        text: 'Hello!',
                        html: '<div>Hello!</div>',
                    },
                    secret: false,
                    description: '',
                    templating: 'liquid',
                },
            ],
        })

        matcher = undefined
        deps = createCdpConsumerDeps(hub, kafkaProducer)
        const kafkaQueue = new CyclotronJobQueueKafka(hub.KAFKA_CLIENT_RACK, hub, hub.CONSUMER_BATCH_SIZE)
        const eventsProducerQueue = new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)
        const hogflowConsumerQueue = new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)
        const emailConsumerQueue = new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)

        eventsConsumer = new CdpEventsConsumer(hub, deps, {
            hogQueue: kafkaQueue,
            hogflowQueue: eventsProducerQueue,
        })
        await Promise.all([kafkaQueue.startAsProducer(), eventsProducerQueue.startAsProducer()])

        hogflowWorker = new CdpCyclotronWorkerHogFlow(hub, deps, hogflowConsumerQueue)
        await hogflowWorker.start()

        emailWorker = new CdpCyclotronWorkerEmail(hub, deps, emailConsumerQueue)
        await emailWorker.start()
    })

    afterEach(async () => {
        await Promise.all([
            eventsConsumer?.stop() ?? Promise.resolve(),
            hogflowWorker?.stop() ?? Promise.resolve(),
            emailWorker?.stop() ?? Promise.resolve(),
            matcher?.stop().catch(() => {}) ?? Promise.resolve(),
        ])
        await kafkaProducer.disconnect()
        await closeHub(hub)
        mockProducerObserver.resetKafkaProducer()
    })

    async function queryCyclotronJobs(): Promise<any[]> {
        const result = await cyclotronPool.query(`SELECT *, status AS status FROM cyclotron_jobs ORDER BY created ASC`)
        return result.rows
    }

    async function bulkEmailPickupsByOutcome(): Promise<Record<string, number>> {
        const metric = register.getSingleMetric('cdp_cyclotron_job_lateness_seconds')
        const samples = metric ? (await metric.get()).values : []
        const pickups: Record<string, number> = {}
        for (const sample of samples) {
            if (
                'metricName' in sample &&
                sample.metricName === 'cdp_cyclotron_job_lateness_seconds_count' &&
                sample.labels.queue === 'email' &&
                sample.labels.priority === '1'
            ) {
                const outcome = String(sample.labels.outcome)
                pickups[outcome] = (pickups[outcome] ?? 0) + sample.value
            }
        }
        return pickups
    }

    async function bulkEmailPickupsSince(before: Record<string, number>): Promise<Record<string, number>> {
        const now = await bulkEmailPickupsByOutcome()
        return Object.fromEntries(
            Object.entries(now)
                .map(([outcome, count]) => [outcome, count - (before[outcome] ?? 0)])
                .filter(([, count]) => count !== 0)
        )
    }

    function createGlobals(
        overrides: Partial<HogFunctionInvocationGlobals['event']> = {}
    ): HogFunctionInvocationGlobals {
        return createHogExecutionGlobals({
            project: { id: team.id } as any,
            event: {
                uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
                event: '$pageview',
                properties: {
                    $current_url: 'https://posthog.com',
                    $lib_version: '1.0.0',
                },
                timestamp: '2024-09-03T09:00:00Z',
                ...overrides,
            } as any,
        })
    }

    const eventNameFilter = (eventName: string) => ({
        filters: { events: [{ id: eventName }], bytecode: ['_H', 1, 32, eventName, 32, 'event', 1, 1, 11] as any[] },
    })

    it('routes the email through the dedicated queue and continues the workflow', async () => {
        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    email_1: {
                        type: 'function_email',
                        config: {
                            template_id: 'template-workflows-e2e-email',
                            inputs: {
                                email: {
                                    value: {
                                        to: { email: 'recipient@example.com', name: 'Recipient' },
                                        from: { integrationId: 1, email: 'sender@posthog.com' },
                                        subject: 'Test Email',
                                        text: 'Test text',
                                        html: '<p>Test html</p>',
                                    },
                                },
                            },
                        },
                    },
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const { backgroundTask } = await eventsConsumer.processBatch([createGlobals()])
        await backgroundTask

        await waitForExpect(() => {
            const sumCounts = (filter: (m: any) => boolean) =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow')
                    .filter(filter)
                    .reduce((sum: number, m: any) => sum + m.value.count, 0)

            expect(sumCounts((m) => m.value.metric_name === 'email_queued')).toBe(1)
            expect(sumCounts((m) => m.value.metric_name === 'email_sent')).toBe(1)
            expect(sumCounts((m) => m.value.metric_name === 'succeeded' && m.value.instance_id === 'exit')).toBe(1)
        }, 15000)

        await waitForExpect(async () => {
            const jobs = await queryCyclotronJobs()
            const terminal = jobs.filter(
                (j: any) => j.status === 'completed' || j.status === 'failed' || j.status === 'canceled'
            )
            expect(terminal.length).toBeGreaterThanOrEqual(1)
        }, 10000)
    })

    it('skips a predicted hard bounce before the email queue and completes the workflow', async () => {
        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    email_1: {
                        type: 'function_email',
                        config: {
                            template_id: 'template-workflows-e2e-email',
                            inputs: {
                                email: {
                                    value: {
                                        to: { email: 'recipient@dead.invalid', name: 'Recipient' },
                                        from: { integrationId: 1, email: 'sender@posthog.com' },
                                        subject: 'Predicted bounce',
                                        text: 'Should never send',
                                        html: '<p>Should never send</p>',
                                    },
                                },
                            },
                        },
                    },
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const { backgroundTask } = await eventsConsumer.processBatch([createGlobals()])
        await backgroundTask

        await waitForExpect(() => {
            const sumCounts = (filter: (m: any) => boolean) =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow')
                    .filter(filter)
                    .reduce((sum: number, m: any) => sum + m.value.count, 0)

            expect(sumCounts((m) => m.value.metric_name === 'email_bounce_prevented')).toBe(1)
            expect(sumCounts((m) => m.value.metric_name === 'succeeded' && m.value.instance_id === 'exit')).toBe(1)

            expect(sumCounts((m) => m.value.metric_name === 'email_queued')).toBe(0)
            expect(sumCounts((m) => m.value.metric_name === 'email_sent')).toBe(0)
            expect(sumCounts((m) => m.value.metric_name === 'email_failed')).toBe(0)
            expect(sumCounts((m) => m.value.metric_name === 'billable_invocation')).toBe(0)
        }, 15000)

        await waitForExpect(async () => {
            const jobs = await queryCyclotronJobs()
            expect(jobs.filter((j: any) => j.status === 'completed').length).toBeGreaterThanOrEqual(1)
            expect(jobs.filter((j: any) => j.status === 'failed').length).toBe(0)
        }, 10000)
    })

    it('sends up to the frequency cap per person, then skips and completes the run', async () => {
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `INSERT INTO workflows_teamworkflowsconfig
                (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                 email_sending_suspension_reason, ses_tenant_sending_status, email_sending_tier,
                 marketing_frequency_cap_max_messages, marketing_frequency_cap_window_days)
             VALUES ($1, false, 'off', '', '', 0, 1, 1)`,
            [team.id],
            'set-team-frequency-cap'
        )
        const frequencyCapValkey = createFrequencyCapValkeyPool(hub)!
        await deleteKeysWithPrefix(frequencyCapValkey, `@posthog/workflows-frequency-cap/${team.id}/`)

        const person: InternalPersonWithDistinctId = {
            id: '1',
            uuid: '5b0c4a6e-2f0c-4a43-9c1e-7f6a1d0b9e21',
            team_id: team.id,
            properties: { email: 'recipient@example.com' },
            created_at: DateTime.utc(),
            version: 1,
            is_identified: true,
            is_user_id: null,
            last_seen_at: null,
            distinct_id: 'capped-distinct-id',
        }
        const personDeps = {
            ...deps,
            personRepository: {
                fetchPerson: jest.fn().mockResolvedValue(person),
                fetchPersonsByDistinctIds: jest.fn().mockResolvedValue([person]),
                fetchPersonsByPersonIds: jest.fn().mockResolvedValue([person]),
                fetchDistinctIdsForPersons: jest.fn().mockResolvedValue({}),
            },
        }
        await Promise.all([hogflowWorker.stop(), emailWorker.stop()])
        hogflowWorker = new CdpCyclotronWorkerHogFlow(
            hub,
            personDeps,
            new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)
        )
        emailWorker = new CdpCyclotronWorkerEmail(
            hub,
            personDeps,
            new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)
        )
        await Promise.all([hogflowWorker.start(), emailWorker.start()])

        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    email_1: {
                        type: 'function_email',
                        config: {
                            template_id: 'template-workflows-e2e-email',
                            inputs: {
                                email: {
                                    value: {
                                        to: { email: 'recipient@example.com', name: 'Recipient' },
                                        from: { integrationId: 1, email: 'sender@posthog.com' },
                                        subject: 'Frequency cap',
                                        text: 'Test text',
                                        html: '<p>Test html</p>',
                                    },
                                },
                            },
                        },
                    },
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const { backgroundTask } = await eventsConsumer.processBatch([
            createGlobals({ uuid: new UUIDT().toString(), distinct_id: 'capped-distinct-id' } as any),
            createGlobals({ uuid: new UUIDT().toString(), distinct_id: 'capped-distinct-id' } as any),
        ])
        await backgroundTask

        await waitForExpect(() => {
            const sumCounts = (filter: (m: any) => boolean) =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow')
                    .filter(filter)
                    .reduce((sum: number, m: any) => sum + m.value.count, 0)

            expect(sumCounts((m) => m.value.metric_name === 'succeeded' && m.value.instance_id === 'exit')).toBe(2)
            expect(sumCounts((m) => m.value.metric_name === 'email_sent')).toBe(1)
            expect(sumCounts((m) => m.value.metric_name === 'message_frequency_capped')).toBe(1)
        }, 15000)

        const jobs = await queryCyclotronJobs()
        expect(jobs.filter((j: any) => j.status === 'completed')).toHaveLength(2)
        expect(jobs.filter((j: any) => j.status === 'failed')).toHaveLength(0)
    })

    it('does not emit duplicate Resuming / Executing / pause logs for the email-queue routing reschedule', async () => {
        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    email_1: {
                        type: 'function_email',
                        config: {
                            template_id: 'template-workflows-e2e-email',
                            inputs: {
                                email: {
                                    value: {
                                        to: { email: 'recipient@example.com', name: 'Recipient' },
                                        from: { integrationId: 1, email: 'sender@posthog.com' },
                                        subject: 'Routing-reschedule log test',
                                        text: 'Test text',
                                        html: '<p>Test html</p>',
                                    },
                                },
                            },
                        },
                    },
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const { backgroundTask } = await eventsConsumer.processBatch([createGlobals()])
        await backgroundTask

        await waitForExpect(async () => {
            const jobs = await queryCyclotronJobs()
            const terminal = jobs.filter(
                (j: any) => j.status === 'completed' || j.status === 'failed' || j.status === 'canceled'
            )
            expect(terminal.length).toBeGreaterThanOrEqual(1)
        }, 15000)

        const logMessages = mockProducerObserver
            .getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)
            .map((m: any) => m.value.message as string)

        expect(logMessages.some((msg) => msg.includes('Email sent to recipient@example.com'))).toBe(true)

        const executingEmailLogs = logMessages.filter((msg) => msg === 'Executing action [Action:email_1]')
        expect(executingEmailLogs).toHaveLength(1)

        const resumingEmailLogs = logMessages.filter(
            (msg) => msg.includes('Resuming workflow execution at') && msg.includes('[Action:email_1]')
        )
        expect(resumingEmailLogs).toHaveLength(0)

        const pauseLogs = logMessages.filter((msg) => msg.startsWith('Workflow will pause until'))
        expect(pauseLogs).toHaveLength(0)
    })

    it('re-routes between hogflow and email queues across email → fetch → email', async () => {
        await insertHogFunctionTemplate(hub.postgres, {
            id: 'template-workflows-e2e-fetch',
            name: 'Workflows E2E Fetch',
            code: `
            let res := fetch(inputs.url, {'method': inputs.method});
            print('Fetch result:', res.status);
            `,
            inputs_schema: [
                { key: 'url', type: 'string', required: true },
                { key: 'method', type: 'string', required: false },
            ],
        })

        mockFetch.mockResolvedValue({
            status: 200,
            headers: { 'Content-Type': 'application/json' },
            json: () => Promise.resolve({ success: true }),
            text: () => Promise.resolve(JSON.stringify({ success: true })),
            dump: () => Promise.resolve(),
        })

        const emailAction = (label: string) => ({
            type: 'function_email' as const,
            config: {
                template_id: 'template-workflows-e2e-email',
                inputs: {
                    email: {
                        value: {
                            to: { email: 'recipient@example.com', name: 'Recipient' },
                            from: { integrationId: 1, email: 'sender@posthog.com' },
                            subject: label,
                            text: label,
                            html: `<p>${label}</p>`,
                        },
                    },
                },
            },
        })

        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    email_1: emailAction('First email'),
                    fetch_1: {
                        type: 'function',
                        config: {
                            template_id: 'template-workflows-e2e-fetch',
                            inputs: {
                                url: { value: 'https://example.com/between-emails' },
                                method: { value: 'POST' },
                            },
                        },
                    },
                    email_2: emailAction('Second email'),
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'fetch_1', type: 'continue' },
                    { from: 'fetch_1', to: 'email_2', type: 'continue' },
                    { from: 'email_2', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const { backgroundTask } = await eventsConsumer.processBatch([createGlobals()])
        await backgroundTask

        await waitForExpect(() => {
            expect(mockFetch).toHaveBeenCalledTimes(1)
            expect(mockFetch).toHaveBeenCalledWith(
                'https://example.com/between-emails',
                expect.objectContaining({ method: 'POST' })
            )
        }, 15000)

        await waitForExpect(() => {
            const sumCounts = (filter: (m: any) => boolean) =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow')
                    .filter(filter)
                    .reduce((sum: number, m: any) => sum + m.value.count, 0)

            expect(sumCounts((m) => m.value.metric_name === 'email_queued')).toBe(2)
            expect(sumCounts((m) => m.value.metric_name === 'email_sent')).toBe(2)
        }, 15000)

        await waitForExpect(async () => {
            const jobs = await queryCyclotronJobs()
            const terminal = jobs.filter(
                (j: any) => j.status === 'completed' || j.status === 'failed' || j.status === 'canceled'
            )
            expect(terminal.length).toBeGreaterThanOrEqual(1)
        }, 10000)
    })

    it('suppresses routing logs in both directions across an email → fetch → email ping-pong', async () => {
        await insertHogFunctionTemplate(hub.postgres, {
            id: 'template-workflows-e2e-fetch',
            name: 'Workflows E2E Fetch',
            code: `
            let res := fetch(inputs.url, {'method': inputs.method});
            print('Fetch result:', res.status);
            `,
            inputs_schema: [
                { key: 'url', type: 'string', required: true },
                { key: 'method', type: 'string', required: false },
            ],
        })

        mockFetch.mockResolvedValue({
            status: 200,
            headers: { 'Content-Type': 'application/json' },
            json: () => Promise.resolve({ success: true }),
            text: () => Promise.resolve(JSON.stringify({ success: true })),
            dump: () => Promise.resolve(),
        })

        const emailAction = (label: string) => ({
            type: 'function_email' as const,
            config: {
                template_id: 'template-workflows-e2e-email',
                inputs: {
                    email: {
                        value: {
                            to: { email: 'recipient@example.com', name: 'Recipient' },
                            from: { integrationId: 1, email: 'sender@posthog.com' },
                            subject: label,
                            text: label,
                            html: `<p>${label}</p>`,
                        },
                    },
                },
            },
        })

        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    email_1: emailAction('Ping-pong email 1'),
                    fetch_1: {
                        type: 'function',
                        config: {
                            template_id: 'template-workflows-e2e-fetch',
                            inputs: {
                                url: { value: 'https://example.com/ping-pong-fetch' },
                                method: { value: 'POST' },
                            },
                        },
                    },
                    email_2: emailAction('Ping-pong email 2'),
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'fetch_1', type: 'continue' },
                    { from: 'fetch_1', to: 'email_2', type: 'continue' },
                    { from: 'email_2', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const { backgroundTask } = await eventsConsumer.processBatch([createGlobals()])
        await backgroundTask

        await waitForExpect(() => {
            const sumCounts = (filter: (m: any) => boolean) =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow')
                    .filter(filter)
                    .reduce((sum: number, m: any) => sum + m.value.count, 0)

            expect(sumCounts((m) => m.value.metric_name === 'email_sent')).toBe(2)
        }, 15000)

        await waitForExpect(async () => {
            const jobs = await queryCyclotronJobs()
            const terminal = jobs.filter(
                (j: any) => j.status === 'completed' || j.status === 'failed' || j.status === 'canceled'
            )
            expect(terminal.length).toBeGreaterThanOrEqual(1)
        }, 10000)

        const logMessages = mockProducerObserver
            .getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)
            .map((m: any) => m.value.message as string)

        expect(logMessages.filter((msg) => msg.includes('Email sent to recipient@example.com'))).toHaveLength(2)

        for (const actionId of ['email_1', 'fetch_1', 'email_2', 'exit']) {
            const executingLogs = logMessages.filter((msg) => msg === `Executing action [Action:${actionId}]`)
            expect(executingLogs).toHaveLength(1)
        }

        for (const actionId of ['email_1', 'fetch_1', 'email_2']) {
            const resumingLogs = logMessages.filter(
                (msg) => msg.includes('Resuming workflow execution at') && msg.includes(`[Action:${actionId}]`)
            )
            expect(resumingLogs).toHaveLength(0)
        }

        const pauseLogs = logMessages.filter((msg) => msg.startsWith('Workflow will pause until'))
        expect(pauseLogs).toHaveLength(0)
    })

    it('keeps logging real pauses (delay before email) while still suppressing the routing reschedule', async () => {
        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    delay_1: { type: 'delay', config: { delay_duration: '0.5s' } },
                    email_1: {
                        type: 'function_email',
                        config: {
                            template_id: 'template-workflows-e2e-email',
                            inputs: {
                                email: {
                                    value: {
                                        to: { email: 'recipient@example.com', name: 'Recipient' },
                                        from: { integrationId: 1, email: 'sender@posthog.com' },
                                        subject: 'After-delay email',
                                        text: 'After-delay email',
                                        html: '<p>After-delay email</p>',
                                    },
                                },
                            },
                        },
                    },
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'delay_1', type: 'continue' },
                    { from: 'delay_1', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const { backgroundTask } = await eventsConsumer.processBatch([createGlobals()])
        await backgroundTask

        await waitForExpect(() => {
            const sumCounts = (filter: (m: any) => boolean) =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .filter((m: any) => m.value.app_source === 'hog_flow')
                    .filter(filter)
                    .reduce((sum: number, m: any) => sum + m.value.count, 0)
            expect(sumCounts((m) => m.value.metric_name === 'email_sent')).toBe(1)
        }, 15000)

        await waitForExpect(async () => {
            const jobs = await queryCyclotronJobs()
            const terminal = jobs.filter(
                (j: any) => j.status === 'completed' || j.status === 'failed' || j.status === 'canceled'
            )
            expect(terminal.length).toBeGreaterThanOrEqual(1)
        }, 10000)

        const logMessages = mockProducerObserver
            .getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)
            .map((m: any) => m.value.message as string)

        expect(logMessages.filter((msg) => msg.includes('Email sent to recipient@example.com'))).toHaveLength(1)

        const pauseLogs = logMessages.filter((msg) => msg.startsWith('Workflow will pause until'))
        expect(pauseLogs).toHaveLength(1)
        const resumeLogs = logMessages.filter((msg) => msg.includes('Resuming workflow execution at'))
        expect(resumeLogs).toHaveLength(1)
    })

    it('wakes a wait_until_condition parked on the email queue after an email step', async () => {
        const emailAction = (label: string) => ({
            type: 'function_email' as const,
            config: {
                template_id: 'template-workflows-e2e-email',
                inputs: {
                    email: {
                        value: {
                            to: { email: 'recipient@example.com', name: 'Recipient' },
                            from: { integrationId: 1, email: 'sender@posthog.com' },
                            subject: label,
                            text: label,
                            html: `<p>${label}</p>`,
                        },
                    },
                },
            },
        })

        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    email_1: emailAction('First email'),
                    wait_condition: {
                        type: 'wait_until_condition',
                        config: {
                            condition: { filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters },
                            events: [eventNameFilter('wakeup_event')],
                            max_wait_duration: '5m',
                        },
                    },
                    email_2: emailAction('Second email'),
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'wait_condition', type: 'continue' },
                    { from: 'wait_condition', to: 'email_2', type: 'branch', index: 0 },
                    { from: 'wait_condition', to: 'exit', type: 'continue' },
                    { from: 'email_2', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const emailsSent = () =>
            mockProducerObserver
                .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                .filter((m: any) => m.value.app_source === 'hog_flow')
                .filter((m: any) => m.value.metric_name === 'email_sent')
                .reduce((sum: number, m: any) => sum + m.value.count, 0)

        const { backgroundTask } = await eventsConsumer.processBatch([createGlobals()])
        await backgroundTask

        await waitForExpect(async () => {
            expect(emailsSent()).toBe(1)
            const jobs = await queryCyclotronJobs()
            expect(jobs.some((j: any) => j.status === 'available' && new Date(j.scheduled) > new Date())).toBe(true)
        }, 15000)

        const parked = (await queryCyclotronJobs()).find(
            (j: any) => j.status === 'available' && new Date(j.scheduled) > new Date()
        )
        expect(parked).toBeDefined()
        expect(parked?.queue_name).toBe('email')
        expect(emailsSent()).toBe(1)

        matcher = new CdpHogflowSubscriptionMatcherConsumer({ ...hub }, deps)
        await matcher.processBatch([createGlobals({ uuid: new UUIDT().toString(), event: 'wakeup_event' })])

        await waitForExpect(() => {
            expect(emailsSent()).toBe(2)
        }, 15000)
    })

    it("a workflow over its sending limit does not hold up another workflow's emails", async () => {
        const buildEmailFlow = (triggerEvent: string, recipient: string): HogFlow =>
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus('active')
                .withExitCondition('exit_only_at_end')
                .withWorkflow({
                    actions: {
                        trigger: {
                            type: 'trigger',
                            config: { type: 'event', ...eventNameFilter(triggerEvent) },
                        },
                        email_1: {
                            type: 'function_email',
                            config: {
                                template_id: 'template-workflows-e2e-email',
                                inputs: {
                                    email: {
                                        value: {
                                            to: { email: recipient, name: 'Recipient' },
                                            from: { integrationId: 1, email: 'sender@posthog.com' },
                                            subject: `To ${recipient}`,
                                            text: 'Test text',
                                            html: '<p>Test html</p>',
                                        },
                                    },
                                },
                            },
                        },
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [
                        { from: 'trigger', to: 'email_1', type: 'continue' },
                        { from: 'email_1', to: 'exit', type: 'continue' },
                    ],
                })
                .build()

        const flowA = buildEmailFlow('signup_a', 'recipient-a@example.com')
        const flowB = buildEmailFlow('signup_b', 'recipient-b@example.com')
        await insertHogFlow(hub.postgres, flowA)
        await insertHogFlow(hub.postgres, flowB)
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `UPDATE posthog_hogflow SET email_sending_rate_limit = $1 WHERE id = $2`,
            [JSON.stringify({ count: 2, period: 'minute' }), flowA.id],
            'set-email-sending-rate-limit'
        )

        const pickupsBefore = await bulkEmailPickupsByOutcome()
        const events = [
            ...Array.from({ length: 8 }, (_, i) =>
                createGlobals({ event: 'signup_a', uuid: new UUIDT().toString(), distinct_id: `person_a_${i}` } as any)
            ),
            ...Array.from({ length: 3 }, (_, i) =>
                createGlobals({ event: 'signup_b', uuid: new UUIDT().toString(), distinct_id: `person_b_${i}` } as any)
            ),
        ]
        const { backgroundTask } = await eventsConsumer.processBatch(events)
        await backgroundTask

        await waitForExpect(async () => {
            const jobs = await queryCyclotronJobs()
            const bJobs = jobs.filter((j: any) => j.function_id === flowB.id)
            expect(bJobs.length).toBe(3)
            expect(bJobs.every((j: any) => j.status === 'completed')).toBe(true)

            const sent = mockProducerObserver
                .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                .filter((m: any) => m.value.app_source === 'hog_flow')
                .filter((m: any) => m.value.metric_name === 'email_sent')
                .reduce((sum: number, m: any) => sum + m.value.count, 0)
            expect(sent).toBe(4)
        }, 15000)

        const jobs = await queryCyclotronJobs()
        const parkedA = jobs.filter(
            (j: any) => j.function_id === flowA.id && j.queue_name === 'email' && j.status === 'available'
        )
        expect(parkedA.length).toBe(7)
        const slots = parkedA.map((j: any) => new Date(j.scheduled).getTime())
        expect(new Set(slots).size).toBe(7)
        for (const slot of slots) {
            expect(slot).toBeGreaterThan(Date.now() + 20_000)
        }
        for (const job of parkedA) {
            expect(job.transition_count).toBeLessThanOrEqual(4)
        }
        expect(await bulkEmailPickupsSince(pickupsBefore)).toEqual({ processed: 4, parked: 7 })
    })

    it("a team over its tier cap does not hold up another team's emails", async () => {
        await emailWorker.stop()
        hub.EMAIL_TEAM_SENDING_CAP_MODE = 'enforce'
        hub.EMAIL_TEAM_SENDING_CAP_DAILY_BY_TIER = '2,240000'
        const enforcedQueue = new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)
        emailWorker = new CdpCyclotronWorkerEmail(hub, deps, enforcedQueue)
        await emailWorker.start()

        const capValkey = createRedisV2PoolFromConfig({
            connection: hub.CDP_REDIS_HOST
                ? {
                      url: hub.CDP_REDIS_HOST,
                      options: { port: hub.CDP_REDIS_PORT, password: hub.CDP_REDIS_PASSWORD },
                  }
                : { url: hub.REDIS_URL },
            poolMinSize: hub.REDIS_POOL_MIN_SIZE,
            poolMaxSize: hub.REDIS_POOL_MAX_SIZE,
        })
        await deleteKeysWithPrefix(capValkey, '@posthog/team-email-rate-day')

        const teamBId = await createTeam(hub.postgres, team.organization_id)
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `INSERT INTO workflows_teamworkflowsconfig
                (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                 email_sending_suspension_reason, ses_tenant_sending_status, email_sending_tier)
             VALUES ($1, false, 'off', '', '', 1)`,
            [teamBId],
            'set-team-email-tier'
        )
        await insertIntegration(hub.postgres, teamBId, {
            id: 2,
            kind: 'email',
            config: {
                email: 'sender@posthog.com',
                name: 'Test Sender',
                domain: 'posthog.com',
                verified: true,
                provider: 'maildev',
            },
        })

        const buildFlow = (teamId: number, integrationId: number, triggerEvent: string, recipient: string): HogFlow =>
            new FixtureHogFlowBuilder()
                .withTeamId(teamId)
                .withStatus('active')
                .withExitCondition('exit_only_at_end')
                .withWorkflow({
                    actions: {
                        trigger: {
                            type: 'trigger',
                            config: { type: 'event', ...eventNameFilter(triggerEvent) },
                        },
                        email_1: {
                            type: 'function_email',
                            config: {
                                template_id: 'template-workflows-e2e-email',
                                inputs: {
                                    email: {
                                        value: {
                                            to: { email: recipient, name: 'Recipient' },
                                            from: { integrationId, email: 'sender@posthog.com' },
                                            subject: `To ${recipient}`,
                                            text: 'Test text',
                                            html: '<p>Test html</p>',
                                        },
                                    },
                                },
                            },
                        },
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [
                        { from: 'trigger', to: 'email_1', type: 'continue' },
                        { from: 'email_1', to: 'exit', type: 'continue' },
                    ],
                })
                .build()

        const flowA = buildFlow(team.id, 1, 'tier_a', 'recipient-tier-a@example.com')
        const flowB = buildFlow(teamBId, 2, 'tier_b', 'recipient-tier-b@example.com')
        await insertHogFlow(hub.postgres, flowA)
        await insertHogFlow(hub.postgres, flowB)

        const teamBGlobals = (i: number): HogFunctionInvocationGlobals =>
            createHogExecutionGlobals({
                project: { id: teamBId } as any,
                event: {
                    uuid: new UUIDT().toString(),
                    event: 'tier_b',
                    distinct_id: `person_tier_b_${i}`,
                    properties: {},
                    timestamp: '2024-09-03T09:00:00Z',
                } as any,
            })

        const pickupsBefore = await bulkEmailPickupsByOutcome()
        const events = [
            ...Array.from({ length: 6 }, (_, i) =>
                createGlobals({
                    event: 'tier_a',
                    uuid: new UUIDT().toString(),
                    distinct_id: `person_tier_a_${i}`,
                } as any)
            ),
            ...Array.from({ length: 3 }, (_, i) => teamBGlobals(i)),
        ]
        const { backgroundTask } = await eventsConsumer.processBatch(events)
        await backgroundTask

        await waitForExpect(async () => {
            const jobs = await queryCyclotronJobs()
            const bJobs = jobs.filter((j: any) => j.function_id === flowB.id)
            expect(bJobs.length).toBe(3)
            expect(bJobs.every((j: any) => j.status === 'completed')).toBe(true)

            const sent = mockProducerObserver
                .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                .filter((m: any) => m.value.app_source === 'hog_flow')
                .filter((m: any) => m.value.metric_name === 'email_sent')
                .reduce((sum: number, m: any) => sum + m.value.count, 0)
            expect(sent).toBe(5)
        }, 15000)

        const jobs = await queryCyclotronJobs()
        const parkedA = jobs.filter(
            (j: any) => j.function_id === flowA.id && j.queue_name === 'email' && j.status === 'available'
        )
        expect(parkedA.length).toBe(4)
        for (const job of parkedA) {
            expect(new Date(job.scheduled).getTime()).toBeGreaterThan(Date.now() + 25 * 60 * 1000)
            expect(job.transition_count).toBeLessThanOrEqual(4)
        }
        expect(await bulkEmailPickupsSince(pickupsBefore)).toEqual({ processed: 5, parked: 4 })
    })

    it('rate-limited variant processes emails end-to-end through the dedicated bucket', async () => {
        await emailWorker.stop()

        const limiterValkey = createRedisV2PoolFromConfig({
            connection: hub.CDP_REDIS_HOST
                ? {
                      url: hub.CDP_REDIS_HOST,
                      options: { port: hub.CDP_REDIS_PORT, password: hub.CDP_REDIS_PASSWORD },
                  }
                : { url: hub.REDIS_URL },
            poolMinSize: hub.REDIS_POOL_MIN_SIZE,
            poolMaxSize: hub.REDIS_POOL_MAX_SIZE,
        })
        const bucketKey = '@posthog-test/ses-e2e/bucket'
        await deleteKeysWithPrefix(limiterValkey, '@posthog-test/ses-e2e/')

        const rateLimitedQueue = new CyclotronJobQueueRateLimitedPostgresV2(hub.CONSUMER_BATCH_SIZE, hub, {
            limiter: new RateLimiterService(limiterValkey, { name: 'ses-e2e' }),
            key: bucketKey,
            capacity: 10,
            refillPerSecond: 10,
            throttledPollDelayMs: 50,
        })
        emailWorker = new CdpCyclotronWorkerEmail(hub, deps, rateLimitedQueue)
        await emailWorker.start()

        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    email_1: {
                        type: 'function_email',
                        config: {
                            template_id: 'template-workflows-e2e-email',
                            inputs: {
                                email: {
                                    value: {
                                        to: { email: 'recipient@example.com', name: 'Recipient' },
                                        from: { integrationId: 1, email: 'sender@posthog.com' },
                                        subject: 'Rate-limited email',
                                        text: 'Test text',
                                        html: '<p>Test html</p>',
                                    },
                                },
                            },
                        },
                    },
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const { backgroundTask } = await eventsConsumer.processBatch([createGlobals()])
        await backgroundTask

        await waitForExpect(() => {
            const emailSentCount = mockProducerObserver
                .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                .filter((m: any) => m.value.app_source === 'hog_flow')
                .filter((m: any) => m.value.metric_name === 'email_sent')
                .reduce((sum: number, m: any) => sum + m.value.count, 0)
            expect(emailSentCount).toBe(1)
        }, 15000)

        const bucket = await limiterValkey.useClient({ name: 'read-bucket' }, (client) => client.hgetall(bucketKey))
        expect(bucket?.ts).toBeTruthy()
        expect(bucket?.pool).toBeTruthy()
    })

    it('rate-limits dequeue when the bucket drains, then drains the queue as it refills', async () => {
        await emailWorker.stop()

        const limiterValkey = createRedisV2PoolFromConfig({
            connection: hub.CDP_REDIS_HOST
                ? {
                      url: hub.CDP_REDIS_HOST,
                      options: { port: hub.CDP_REDIS_PORT, password: hub.CDP_REDIS_PASSWORD },
                  }
                : { url: hub.REDIS_URL },
            poolMinSize: hub.REDIS_POOL_MIN_SIZE,
            poolMaxSize: hub.REDIS_POOL_MAX_SIZE,
        })
        const bucketKey = '@posthog-test/ses-e2e-throttled/bucket'
        await deleteKeysWithPrefix(limiterValkey, '@posthog-test/ses-e2e-throttled/')

        const limiterName = 'ses-e2e-throttled'
        const rateLimitedQueue = new CyclotronJobQueueRateLimitedPostgresV2(hub.CONSUMER_BATCH_SIZE, hub, {
            limiter: new RateLimiterService(limiterValkey, { name: limiterName }),
            key: bucketKey,
            capacity: 1,
            refillPerSecond: 5,
            throttledPollDelayMs: 50,
        })
        emailWorker = new CdpCyclotronWorkerEmail(hub, deps, rateLimitedQueue)
        await emailWorker.start()

        const readDeniedCount = async (): Promise<number> => {
            const metric = register.getSingleMetric('cdp_rate_limiter_claim_total')
            if (!metric) {
                return 0
            }
            const data = await metric.get()
            return data.values
                .filter((v: any) => v.labels.result === 'denied' && v.labels.limiter === limiterName)
                .reduce((sum: number, v: any) => sum + v.value, 0)
        }
        const deniedBefore = await readDeniedCount()

        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    email_1: {
                        type: 'function_email',
                        config: {
                            template_id: 'template-workflows-e2e-email',
                            inputs: {
                                email: {
                                    value: {
                                        to: { email: 'recipient@example.com', name: 'Recipient' },
                                        from: { integrationId: 1, email: 'sender@posthog.com' },
                                        subject: 'Throttled email',
                                        text: 'Test text',
                                        html: '<p>Test html</p>',
                                    },
                                },
                            },
                        },
                    },
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const events = Array.from({ length: 3 }, () => createGlobals({ uuid: new UUIDT().toString() }))
        const { backgroundTask } = await eventsConsumer.processBatch(events)
        await backgroundTask

        await waitForExpect(() => {
            const emailSentCount = mockProducerObserver
                .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                .filter((m: any) => m.value.app_source === 'hog_flow')
                .filter((m: any) => m.value.metric_name === 'email_sent')
                .reduce((sum: number, m: any) => sum + m.value.count, 0)
            expect(emailSentCount).toBe(3)
        }, 20000)

        const deniedAfter = await readDeniedCount()
        expect(deniedAfter - deniedBefore).toBeGreaterThan(0)
    })

    it('claims only the visible row count (sparse traffic does not drain the bucket)', async () => {
        await emailWorker.stop()

        const limiterValkey = createRedisV2PoolFromConfig({
            connection: hub.CDP_REDIS_HOST
                ? {
                      url: hub.CDP_REDIS_HOST,
                      options: { port: hub.CDP_REDIS_PORT, password: hub.CDP_REDIS_PASSWORD },
                  }
                : { url: hub.REDIS_URL },
            poolMinSize: hub.REDIS_POOL_MIN_SIZE,
            poolMaxSize: hub.REDIS_POOL_MAX_SIZE,
        })
        const bucketKey = '@posthog-test/ses-e2e-presize/bucket'
        await deleteKeysWithPrefix(limiterValkey, '@posthog-test/ses-e2e-presize/')

        const capacity = 10
        const rateLimitedQueue = new CyclotronJobQueueRateLimitedPostgresV2(hub.CONSUMER_BATCH_SIZE, hub, {
            limiter: new RateLimiterService(limiterValkey, { name: 'ses-e2e-presize' }),
            key: bucketKey,
            capacity,
            refillPerSecond: 0,
            throttledPollDelayMs: 50,
        })
        emailWorker = new CdpCyclotronWorkerEmail(hub, deps, rateLimitedQueue)
        await emailWorker.start()

        const hogFlow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withExitCondition('exit_only_at_end')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                    },
                    email_1: {
                        type: 'function_email',
                        config: {
                            template_id: 'template-workflows-e2e-email',
                            inputs: {
                                email: {
                                    value: {
                                        to: { email: 'recipient@example.com', name: 'Recipient' },
                                        from: { integrationId: 1, email: 'sender@posthog.com' },
                                        subject: 'Sparse-traffic email',
                                        text: 'Test text',
                                        html: '<p>Test html</p>',
                                    },
                                },
                            },
                        },
                    },
                    exit: { type: 'exit', config: {} },
                },
                edges: [
                    { from: 'trigger', to: 'email_1', type: 'continue' },
                    { from: 'email_1', to: 'exit', type: 'continue' },
                ],
            })
            .build()
        await insertHogFlow(hub.postgres, hogFlow)

        const { backgroundTask } = await eventsConsumer.processBatch([createGlobals({ uuid: new UUIDT().toString() })])
        await backgroundTask

        await waitForExpect(() => {
            const emailSentCount = mockProducerObserver
                .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                .filter((m: any) => m.value.app_source === 'hog_flow')
                .filter((m: any) => m.value.metric_name === 'email_sent')
                .reduce((sum: number, m: any) => sum + m.value.count, 0)
            expect(emailSentCount).toBe(1)
        }, 15000)

        const bucket = await limiterValkey.useClient({ name: 'read-bucket' }, (client) => client.hgetall(bucketKey))
        const pool = parseFloat(bucket?.pool ?? '0')
        expect(pool).toBeGreaterThanOrEqual(capacity - 1)
    })

    describe('message_assets bulk capture', () => {
        const buildEmailWorkflow = (subject: string) =>
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus('active')
                .withExitCondition('exit_only_at_end')
                .withWorkflow({
                    actions: {
                        trigger: {
                            type: 'trigger',
                            config: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                        },
                        email_1: {
                            type: 'function_email',
                            config: {
                                template_id: 'template-workflows-e2e-email',
                                inputs: {
                                    email: {
                                        value: {
                                            to: { email: 'recipient@example.com', name: 'Recipient' },
                                            from: { integrationId: 1, email: 'sender@posthog.com' },
                                            subject,
                                            text: 'plain text body',
                                            html: `<p>${subject}</p>`,
                                        },
                                    },
                                },
                            },
                        },
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [
                        { from: 'trigger', to: 'email_1', type: 'continue' },
                        { from: 'email_1', to: 'exit', type: 'continue' },
                    ],
                })
                .build()

        const assetMessages = (): { key: string; value: any }[] =>
            mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_MESSAGE_ASSETS) as any

        it('produces one message_assets row per workflow email with the rendered HTML and metadata', async () => {
            const hogFlow = buildEmailWorkflow('Asset bulk-capture single')
            await insertHogFlow(hub.postgres, hogFlow)

            const { backgroundTask } = await eventsConsumer.processBatch([createGlobals()])
            await backgroundTask

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                const terminal = jobs.filter(
                    (j: any) => j.status === 'completed' || j.status === 'failed' || j.status === 'canceled'
                )
                expect(terminal.length).toBeGreaterThanOrEqual(1)
            }, 15000)

            await waitForExpect(() => {
                const rows = assetMessages()
                expect(rows).toHaveLength(1)

                const row = rows[0].value as Record<string, any>
                expect(row.team_id).toBe(team.id)
                expect(row.function_kind).toBe('hog_flow')
                expect(row.kind).toBe('email')
                expect(row.status).toBe('sent')
                expect(row.action_id).toBe('email_1')
                expect(row.recipient).toBe('recipient@example.com')
                expect(row.subject).toBe('Asset bulk-capture single')
                expect(row.html).toBe('<p>Asset bulk-capture single</p>')
                expect(rows[0].key).toBe(row.invocation_id)
            }, 15000)
        })

        it('bulk-captures every asset when multiple workflow runs share a batch', async () => {
            const hogFlow = buildEmailWorkflow('Bulk asset capture')
            await insertHogFlow(hub.postgres, hogFlow)

            const { backgroundTask } = await eventsConsumer.processBatch([
                createGlobals({ uuid: 'aaaaaaaa-0000-0000-0000-000000000001' as any }),
                createGlobals({ uuid: 'aaaaaaaa-0000-0000-0000-000000000002' as any }),
                createGlobals({ uuid: 'aaaaaaaa-0000-0000-0000-000000000003' as any }),
            ])
            await backgroundTask

            await waitForExpect(async () => {
                const jobs = await queryCyclotronJobs()
                const terminal = jobs.filter(
                    (j: any) => j.status === 'completed' || j.status === 'failed' || j.status === 'canceled'
                )
                expect(terminal.length).toBeGreaterThanOrEqual(3)
            }, 20000)

            await waitForExpect(() => {
                const rows = assetMessages()
                expect(rows.length).toBeGreaterThanOrEqual(3)

                const invocationIds = new Set(rows.map((r) => (r.value as any).invocation_id))
                expect(invocationIds.size).toBeGreaterThanOrEqual(3)

                for (const row of rows) {
                    const value = row.value as Record<string, any>
                    expect(value.subject).toBe('Bulk asset capture')
                    expect(value.html).toBe('<p>Bulk asset capture</p>')
                    expect(value.kind).toBe('email')
                    expect(value.status).toBe('sent')
                    expect(row.key).toBe(value.invocation_id)
                }
            }, 20000)
        })
    })
})

describe('Workflows E2E: batch resolver dispatch via cdp-api', () => {
    jest.setTimeout(60000)

    const CYCLOTRON_NODE_DB_URL =
        process.env.CYCLOTRON_NODE_DATABASE_URL ?? 'postgres://posthog:posthog@localhost:5432/test_cyclotron_node'

    let hub: Hub
    let team: Team
    let cyclotronPool: Pool
    let app: express.Application
    let server: any
    let api: CdpApi
    let batchResolverProducer: CyclotronV2Manager
    let deps: ReturnType<typeof createCdpConsumerDeps>
    let kafkaProducer: KafkaProducerWrapper
    let mockProducerObserver: KafkaProducerObserver
    let resolverWorker: CdpCyclotronWorkerBatchResolve | undefined

    beforeAll(async () => {
        cyclotronPool = new Pool({ connectionString: CYCLOTRON_NODE_DB_URL })

        MockKafkaProducerWrapper.create = jest.fn((...args) => ActualKafkaProducerWrapper.create(...args))
        await ensureKafkaTopics([...TEST_KAFKA_TOPICS, KAFKA_HOG_INVOCATION_RESULTS])

        hub = await createHub({
            SITE_URL: 'http://localhost:8000',
        })
        hub.HOG_INVOCATION_RESULTS_ENABLED = true

        const { createMockJobQueue } = require('../../tests/helpers/mocks/job-queue.mock')
        kafkaProducer = await ActualKafkaProducerWrapper.create(hub.KAFKA_CLIENT_RACK)
        mockProducerObserver = new KafkaProducerObserver(kafkaProducer)
        deps = createCdpConsumerDeps(hub, kafkaProducer)
        batchResolverProducer = new CyclotronV2Manager({
            pool: { dbUrl: CYCLOTRON_NODE_DB_URL, maxConnections: 5 },
            ...CYCLOTRON_QUEUE_ROLES,
        })
        api = new CdpApi(
            hub,
            deps,
            { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() },
            batchResolverProducer
        )
        app = setupExpressApp()
        app.use('/', api.router())
        server = app.listen(0, () => {})
    })

    afterAll(async () => {
        server?.close()
        await batchResolverProducer?.disconnect()
        await kafkaProducer?.disconnect()
        await closeHub(hub)
        await cyclotronPool.end()
    })

    beforeEach(async () => {
        await resetTestDatabase()
        await cyclotronPool.query(`DELETE FROM cyclotron_jobs`)
        team = await getFirstTeam(hub.postgres)
        resolverWorker = undefined
        mockProducerObserver.resetKafkaProducer()
    })

    afterEach(async () => {
        await resolverWorker?.stop()
    })

    function buildResolverConsumer(
        wrapJob?: (job: CyclotronV2DequeuedJob) => CyclotronV2DequeuedJob
    ): CdpCyclotronWorkerBatchResolve {
        const cyclotronWorker = new CyclotronV2Worker({
            pool: { dbUrl: CYCLOTRON_NODE_DB_URL, maxConnections: 10 },
            queueName: HOGFLOW_BATCH_RESOLVE_QUEUE,
            fairDequeueQueues: CYCLOTRON_QUEUE_ROLES.fairDequeueQueues,
            pollDelayMs: 100,
            batchMaxSize: 1,
            heartbeatTimeoutMs: hub.CDP_HOG_FLOW_BATCH_AUDIENCE_FETCH_TIMEOUT_MS + 30_000,
        })
        const workerForConsumer = wrapJob
            ? ({
                  connect: (callback: (jobs: CyclotronV2DequeuedJob[]) => Promise<void>) =>
                      cyclotronWorker.connect((jobs) => callback(jobs.map(wrapJob))),
                  disconnect: () => cyclotronWorker.disconnect(),
                  isHealthy: () => cyclotronWorker.isHealthy(),
              } as unknown as CyclotronV2Worker)
            : cyclotronWorker
        const internalFetchService = new InternalFetchService(hub.INTERNAL_API_BASE_URL, hub.INTERNAL_API_SECRET)
        const queryService = new HogFlowBatchPersonQueryService(
            internalFetchService,
            hub.CDP_HOG_FLOW_BATCH_AUDIENCE_FETCH_TIMEOUT_MS
        )
        return new CdpCyclotronWorkerBatchResolve(hub, deps, workerForConsumer, queryService, internalFetchService)
    }

    async function insertActiveBatchFlow(triggerMasking?: HogFlow['trigger_masking']): Promise<HogFlow> {
        const flow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withTriggerMasking(triggerMasking)
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: {
                            type: 'batch',
                            filters: { properties: [{ key: 'plan', value: 'enterprise', type: 'person' }] },
                        },
                    },
                    function_1: {
                        type: 'function',
                        config: {
                            template_id: 'template-workflows-e2e-fetch',
                            inputs: { url: { value: 'https://example.com/batch' } },
                        },
                    },
                },
                edges: [{ from: 'trigger', to: 'function_1', type: 'continue' }],
            })
            .build()
        return await insertHogFlow(hub.postgres, flow)
    }

    const batchRunBody = (maxAudienceSize: number): Record<string, unknown> => ({
        filters: { filter_test_accounts: false },
        max_audience_size: maxAudienceSize,
        audience_snapshot: { wait_until: new Date(Date.now() + 3600 * 1000).toISOString() },
    })

    const readyAudienceSnapshot = (): FetchResponse => ({
        status: 200,
        headers: {},
        json: () => Promise.resolve({}),
        text: () => Promise.resolve(JSON.stringify({ status: 'ready', audience_size: null, error: null })),
        dump: () => Promise.resolve(),
    })

    it('POST /batch_invocations with flag on creates a resolver cyclotron job with the right shape', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()

        const response = await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${parentRunId}`)
            .send({
                filters: { filter_test_accounts: false },
                max_audience_size: 750,
                variables: { greeting: 'hi' },
                group_type_index: 2,
            })
            .expect(200)

        expect(response.body).toEqual({ status: 'queued' })

        const rows = await cyclotronPool.query<{
            id: string
            queue_name: string
            status: string
            parent_run_id: string
            team_id: number
            function_id: string
            state: Buffer | null
        }>(
            `SELECT id, queue_name, status::text AS status, parent_run_id, team_id, function_id, state
             FROM cyclotron_jobs
             WHERE queue_name = 'hogflow_batch_resolve' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(rows.rows).toHaveLength(1)
        const job = rows.rows[0]
        expect(job.status).toBe('available')
        expect(job.parent_run_id).toBe(parentRunId)
        expect(job.team_id).toBe(team.id)
        expect(job.function_id).toBe(flow.id)

        const state = parseJSON((job.state as Buffer).toString('utf-8')) as Record<string, unknown>
        expect(state).toMatchObject({
            batchJobId: parentRunId,
            teamId: team.id,
            hogFlowId: flow.id,
            maxAudienceSize: 750,
            variables: { greeting: 'hi' },
            groupTypeIndex: 2,
            cursor: null,
            totalEnqueued: 0,
            pagesProcessed: 0,
        })
        expect(state.pendingTerminal).toBeUndefined()
    })

    it('rejects with 400 when the workflow is not a batch trigger', async () => {
        const flow = new FixtureHogFlowBuilder()
            .withTeamId(team.id)
            .withStatus('active')
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: { type: 'event', filters: {} },
                    },
                    function_1: {
                        type: 'function',
                        config: {
                            template_id: 'template-workflows-e2e-fetch',
                            inputs: { url: { value: 'https://example.com/' } },
                        },
                    },
                },
                edges: [{ from: 'trigger', to: 'function_1', type: 'continue' }],
            })
            .build()
        const inserted = await insertHogFlow(hub.postgres, flow)
        const parentRunId = new UUIDT().toString()

        await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${inserted.id}/batch_invocations/${parentRunId}`)
            .send({ filters: { filter_test_accounts: false } })
            .expect(400)

        const rows = await cyclotronPool.query(`SELECT id FROM cyclotron_jobs WHERE parent_run_id = $1`, [parentRunId])
        expect(rows.rows).toHaveLength(0)
    })

    it('full lifecycle: HTTP POST → resolver chunks 3 pages → children enqueued → Django PUT status=completed', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()

        const personIds = [
            new UUIDT().toString(),
            new UUIDT().toString(),
            new UUIDT().toString(),
            new UUIDT().toString(),
            new UUIDT().toString(),
        ]
        const statusPuts: Array<{ status: string }> = []
        let personPageCalls = 0

        mockInternalFetch.mockImplementation((url: string, opts: any) => {
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            if (url.endsWith('/audience_page')) {
                personPageCalls += 1
                const pages = [
                    { users_affected: personIds.slice(0, 2), cursor: 'c1', has_more: true },
                    { users_affected: personIds.slice(2, 4), cursor: 'c2', has_more: true },
                    { users_affected: personIds.slice(4), cursor: null, has_more: false },
                ]
                const page = pages[Math.min(personPageCalls - 1, pages.length - 1)]
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve(JSON.stringify(page)),
                    dump: () => Promise.resolve(),
                })
            }
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                statusPuts.push(parseJSON(opts.body) as { status: string })
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('{}'),
                    dump: () => Promise.resolve(),
                })
            }
            return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        })

        await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${parentRunId}`)
            .send(batchRunBody(1000))
            .expect(200)

        resolverWorker = buildResolverConsumer()
        await resolverWorker.start()

        await waitForExpect(() => {
            expect(statusPuts).toHaveLength(1)
        }, 20000)

        expect(personPageCalls).toBe(3)
        expect(statusPuts[0]).toEqual({ status: 'completed' })

        const children = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(children.rows).toHaveLength(personIds.length)

        await waitForExpect(() => {
            const triggered = mockProducerObserver
                .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                .filter((m: any) => m.value.app_source === 'hog_flow' && m.value.metric_name === 'triggered')
            expect(triggered.reduce((total, m: any) => total + m.value.count, 0)).toBe(personIds.length)
            for (const metric of triggered) {
                expect((metric as any).value.app_source_id).toBe(parentRunId)
                expect((metric as any).value.instance_id).toBe('')
            }

            const rows = mockProducerObserver
                .getProducedKafkaMessagesForTopic(KAFKA_HOG_INVOCATION_RESULTS)
                .map((m: any) => m.value)
            expect(rows).toHaveLength(personIds.length)
            for (const row of rows) {
                expect(row.function_kind).toBe('hog_flow')
                expect(row.function_id).toBe(flow.id)
                expect(row.parent_run_id).toBe(parentRunId)
                expect(row.status).toBe('running')
            }
        }, 10000)
    })

    it.each([
        ['refuses a batch that starts over the workflow quota', 0, 'failed', 0],
        ['finishes a batch that goes over the workflow quota after its first page', 1, 'completed', 4],
    ])('%s', async (_name, pagesBeforeLimit, expectedStatus, expectedChildren) => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()
        const statusPuts: Array<{ status: string }> = []
        let personPageCalls = 0

        mockInternalFetch.mockImplementation(async (url: string, opts: any) => {
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            if (url.endsWith('/audience_page')) {
                personPageCalls += 1
                if (personPageCalls === pagesBeforeLimit) {
                    await setTeamQuotaLimited(hub, team, 'workflow_destinations_dispatched', true)
                }
                const page =
                    personPageCalls === 1
                        ? {
                              users_affected: [new UUIDT().toString(), new UUIDT().toString()],
                              cursor: 'c1',
                              has_more: true,
                          }
                        : {
                              users_affected: [new UUIDT().toString(), new UUIDT().toString()],
                              cursor: null,
                              has_more: false,
                          }
                return {
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve(JSON.stringify(page)),
                    dump: async () => {},
                }
            }
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                statusPuts.push(parseJSON(opts.body) as { status: string })
                return {
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('{}'),
                    dump: async () => {},
                }
            }
            throw new Error(`Unexpected internalFetch call to ${url}`)
        })

        try {
            await setTeamQuotaLimited(hub, team, 'workflow_destinations_dispatched', pagesBeforeLimit === 0)
            await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${parentRunId}`)
                .send(batchRunBody(1000))
                .expect(200)

            resolverWorker = buildResolverConsumer()
            await resolverWorker.start()

            await waitForExpect(() => expect(statusPuts).toHaveLength(1), 20000)
            expect(statusPuts[0]).toMatchObject({ status: expectedStatus })
            const children = await cyclotronPool.query(
                `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
                [parentRunId]
            )
            expect(children.rows).toHaveLength(expectedChildren)
        } finally {
            await setTeamQuotaLimited(hub, team, 'workflow_destinations_dispatched', false)
        }
    })

    it('keeps the job lock and worker health during a slow audience fetch', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()
        const personId = new UUIDT().toString()
        const originalTimeout = hub.CDP_HOG_FLOW_BATCH_AUDIENCE_FETCH_TIMEOUT_MS
        hub.CDP_HOG_FLOW_BATCH_AUDIENCE_FETCH_TIMEOUT_MS = 45_000
        const audiencePage = Promise.withResolvers<void>()
        const statusPuts: Array<{ status: string }> = []
        let audienceCalls = 0
        const janitor = new CyclotronV2Janitor({
            pool: { dbUrl: CYCLOTRON_NODE_DB_URL },
            stallTimeoutMs: 15_000,
            maxTouchCount: 2,
            cleanupGraceMs: 99_999_000,
            cleanupBatchSize: 100,
            cleanupIntervalMs: 60_000,
        })

        mockInternalFetch.mockImplementation(async (url: string, opts: any) => {
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            if (url.endsWith('/audience_page')) {
                audienceCalls += 1
                expect(opts.timeoutMs).toBe(45_000)
                await audiencePage.promise
                return {
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () =>
                        Promise.resolve(JSON.stringify({ users_affected: [personId], cursor: null, has_more: false })),
                    dump: async () => {},
                }
            }
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                statusPuts.push(parseJSON(opts.body) as { status: string })
                return {
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('{}'),
                    dump: async () => {},
                }
            }
            throw new Error(`Unexpected internalFetch call to ${url}`)
        })

        try {
            await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${parentRunId}`)
                .send(batchRunBody(1000))
                .expect(200)

            resolverWorker = buildResolverConsumer()
            await resolverWorker.start()
            await waitForExpect(() => expect(audienceCalls).toBe(1), 5000)
            await new Promise((resolve) => setTimeout(resolve, 32_000))

            expect(resolverWorker.isHealthy().status).toBe('ok')
            const sweep = await janitor.runOnce()
            expect(sweep.stalled).toBe(0)
            expect(sweep.poisoned).toBe(0)

            audiencePage.resolve()
            await waitForExpect(() => expect(statusPuts).toEqual([{ status: 'completed' }]), 10_000)
            expect(audienceCalls).toBe(1)
            const jobs = await cyclotronPool.query(
                'SELECT queue_name, janitor_touch_count FROM cyclotron_jobs WHERE parent_run_id = $1',
                [parentRunId]
            )
            expect(jobs.rows.filter((job) => job.queue_name === 'hogflow')).toHaveLength(1)
            for (const job of jobs.rows) {
                expect(job.janitor_touch_count).toBe(0)
            }
        } finally {
            audiencePage.resolve()
            hub.CDP_HOG_FLOW_BATCH_AUDIENCE_FETCH_TIMEOUT_MS = originalTimeout
            await janitor.stop()
        }
    }, 60_000)

    it('trigger_masking suppresses re-enrolling the same person across two batch runs', async () => {
        const flow = await insertActiveBatchFlow(HOG_FLOW_MASK_EXAMPLES.oncePerTimePeriod.trigger_masking)
        const personId = new UUIDT().toString()
        const statusPuts: Array<{ status: string }> = []

        mockInternalFetch.mockImplementation((url: string, opts: any) => {
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            if (url.endsWith('/audience_page')) {
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () =>
                        Promise.resolve(JSON.stringify({ users_affected: [personId], cursor: null, has_more: false })),
                    dump: () => Promise.resolve(),
                })
            }
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                statusPuts.push(parseJSON(opts.body) as { status: string })
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('{}'),
                    dump: () => Promise.resolve(),
                })
            }
            return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        })

        resolverWorker = buildResolverConsumer()
        await resolverWorker.start()

        const firstRunId = new UUIDT().toString()
        await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${firstRunId}`)
            .send(batchRunBody(1000))
            .expect(200)

        await waitForExpect(() => {
            expect(statusPuts).toHaveLength(1)
        }, 20000)

        const firstRunChildren = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [firstRunId]
        )
        expect(firstRunChildren.rows).toHaveLength(1)

        const secondRunId = new UUIDT().toString()
        await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${secondRunId}`)
            .send(batchRunBody(1000))
            .expect(200)

        await waitForExpect(() => {
            expect(statusPuts).toHaveLength(2)
        }, 20000)

        const secondRunChildren = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [secondRunId]
        )
        expect(secondRunChildren.rows).toHaveLength(0)
    })

    it('failed page commit releases mask claims, so the stall-recovery replay still enrolls', async () => {
        const flow = await insertActiveBatchFlow(HOG_FLOW_MASK_EXAMPLES.oncePerTimePeriod.trigger_masking)
        const personId = new UUIDT().toString()
        const statusPuts: Array<{ status: string }> = []

        mockInternalFetch.mockImplementation((url: string, opts: any) => {
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            if (url.endsWith('/audience_page')) {
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () =>
                        Promise.resolve(JSON.stringify({ users_affected: [personId], cursor: null, has_more: false })),
                    dump: () => Promise.resolve(),
                })
            }
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                statusPuts.push(parseJSON(opts.body) as { status: string })
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('{}'),
                    dump: () => Promise.resolve(),
                })
            }
            return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        })

        let commitFailuresLeft = 1
        resolverWorker = buildResolverConsumer((job) => ({
            ...job,
            bulkCreateAndCheckIn: (input) => {
                if (commitFailuresLeft > 0) {
                    commitFailuresLeft--
                    return Promise.reject(new Error('injected commit failure'))
                }
                return job.bulkCreateAndCheckIn(input)
            },
        }))
        await resolverWorker.start()

        const parentRunId = new UUIDT().toString()
        await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${parentRunId}`)
            .send(batchRunBody(1000))
            .expect(200)

        const maskRedis = createRedisV2PoolFromConfig({
            connection: hub.CDP_REDIS_HOST
                ? {
                      url: hub.CDP_REDIS_HOST,
                      options: { port: hub.CDP_REDIS_PORT, password: hub.CDP_REDIS_PASSWORD },
                  }
                : { url: hub.REDIS_URL },
            poolMinSize: hub.REDIS_POOL_MIN_SIZE,
            poolMaxSize: hub.REDIS_POOL_MAX_SIZE,
        })
        await waitForExpect(async () => {
            expect(commitFailuresLeft).toBe(0)
            const maskCounters = await maskRedis.useClient({ name: 'mask-peek' }, async (client) => {
                const keys = await client.keys(`@posthog-test/hog-masker/mask/${flow.id}/*`)
                return Promise.all(keys.map((key) => client.get(key)))
            })
            expect(maskCounters).toEqual(['0'])
        }, 20000)

        await cyclotronPool.query(
            `UPDATE cyclotron_jobs SET status = 'available', lock_id = NULL, last_heartbeat = NULL
             WHERE queue_name = $1 AND parent_run_id = $2`,
            [HOGFLOW_BATCH_RESOLVE_QUEUE, parentRunId]
        )

        await waitForExpect(() => {
            expect(statusPuts).toEqual([{ status: 'completed' }])
        }, 20000)

        const children = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(children.rows).toHaveLength(1)
    })

    it('failed lifecycle: workflow deleted before processing → resolver transitions to failed → Django PUT status=failed', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()
        const statusPuts: Array<{ status: string }> = []

        mockInternalFetch.mockImplementation((url: string, opts: any) => {
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                statusPuts.push(parseJSON(opts.body) as { status: string })
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('{}'),
                    dump: () => Promise.resolve(),
                })
            }
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        })

        await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${parentRunId}`)
            .send(batchRunBody(1000))
            .expect(200)

        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `DELETE FROM posthog_hogflow WHERE id = $1`,
            [flow.id],
            'delete-hogflow-for-test'
        )

        resolverWorker = buildResolverConsumer()
        await resolverWorker.start()

        await waitForExpect(() => {
            expect(statusPuts).toHaveLength(1)
        }, 20000)

        expect(statusPuts[0]).toEqual({ status: 'failed' })

        const children = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(children.rows).toHaveLength(0)
    })

    it('a workflow the read replica has not caught up on yet still runs instead of failing as deleted', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()
        const personIds = [new UUIDT().toString(), new UUIDT().toString()]
        const statusPuts: Array<{ status: string }> = []

        mockInternalFetch.mockImplementation((url: string, opts: any) => {
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            const body = url.endsWith('/audience_page')
                ? JSON.stringify({ users_affected: personIds, cursor: null, has_more: false })
                : '{}'
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                statusPuts.push(parseJSON(opts.body) as { status: string })
            } else if (!url.endsWith('/audience_page')) {
                return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
            }
            return Promise.resolve({
                status: 200,
                headers: {},
                json: () => Promise.resolve({}),
                text: () => Promise.resolve(body),
                dump: () => Promise.resolve(),
            })
        })

        await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${parentRunId}`)
            .send(batchRunBody(1000))
            .expect(200)

        const replicaHidden = hideHogFlowsFromReplica(hub.postgres, [flow.id])
        try {
            resolverWorker = buildResolverConsumer()
            await resolverWorker.start()

            await waitForExpect(() => {
                expect(statusPuts).toHaveLength(1)
            }, 20000)
        } finally {
            replicaHidden.mockRestore()
        }

        expect(statusPuts[0]).toEqual({ status: 'completed' })
        const children = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(children.rows).toHaveLength(personIds.length)
    })

    it('Django down: resolver retries the terminal PUT instead of acking', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()
        const personIds = [new UUIDT().toString()]
        let putAttempts = 0

        mockInternalFetch.mockImplementation((url: string) => {
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            if (url.endsWith('/audience_page')) {
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () =>
                        Promise.resolve(
                            JSON.stringify({
                                users_affected: personIds,
                                cursor: null,
                                has_more: false,
                            })
                        ),
                    dump: () => Promise.resolve(),
                })
            }
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                putAttempts += 1
                return Promise.resolve({
                    status: 503,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('Service Unavailable'),
                    dump: () => Promise.resolve(),
                })
            }
            return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        })

        await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${parentRunId}`)
            .send(batchRunBody(1000))
            .expect(200)

        resolverWorker = buildResolverConsumer()
        await resolverWorker.start()

        await waitForExpect(() => {
            expect(putAttempts).toBeGreaterThanOrEqual(1)
        }, 20000)

        const rows = await cyclotronPool.query<{ status: string; state: Buffer | null }>(
            `SELECT status::text AS status, state FROM cyclotron_jobs
             WHERE queue_name = 'hogflow_batch_resolve' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(rows.rows).toHaveLength(1)
        expect(rows.rows[0].status).toBe('available')
        const state = parseJSON((rows.rows[0].state as Buffer).toString('utf-8')) as { pendingTerminal?: string }
        expect(state.pendingTerminal).toBe('completed')
    })

    it('audience fetch failure: resolver reschedules with backoff, cursor unchanged, no children enqueued', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()
        let fetchAttempts = 0

        mockInternalFetch.mockImplementation((url: string) => {
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            if (url.endsWith('/audience_page')) {
                fetchAttempts += 1
                return Promise.reject(new Error('The operation was aborted due to timeout'))
            }
            return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        })

        await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${parentRunId}`)
            .send(batchRunBody(1000))
            .expect(200)

        resolverWorker = buildResolverConsumer()
        await resolverWorker.start()

        await waitForExpect(() => {
            expect(fetchAttempts).toBeGreaterThanOrEqual(1)
        }, 20000)

        const rows = await cyclotronPool.query<{ status: string; state: Buffer | null }>(
            `SELECT status::text AS status, state FROM cyclotron_jobs
             WHERE queue_name = 'hogflow_batch_resolve' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(rows.rows).toHaveLength(1)
        expect(rows.rows[0].status).toBe('available')
        const state = parseJSON((rows.rows[0].state as Buffer).toString('utf-8')) as {
            cursor: string | null
            totalEnqueued: number
            pagesProcessed: number
            pendingTerminal?: string
        }
        expect(state.cursor).toBeNull()
        expect(state.totalEnqueued).toBe(0)
        expect(state.pagesProcessed).toBe(0)
        expect(state.pendingTerminal).toBeUndefined()

        const children = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(children.rows).toHaveLength(0)
    })

    it('truncation: pre-existing job at maxAudienceSize skips fetch + emits customer log + writes status=completed', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()
        const statusPuts: Array<{ status: string }> = []

        mockInternalFetch.mockImplementation((url: string, opts: any) => {
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                statusPuts.push(parseJSON(opts.body) as { status: string })
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('{}'),
                    dump: () => Promise.resolve(),
                })
            }
            return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        })

        const cappedState = serializeResolverState({
            batchJobId: parentRunId,
            teamId: team.id,
            hogFlowId: flow.id,
            filters: { properties: [], filter_test_accounts: false },
            variables: {},
            maxAudienceSize: 100,
            cursor: 'some-cursor',
            totalEnqueued: 100,
            pagesProcessed: 1,
            attempts: 0,
            startedAt: new Date().toISOString(),
        })
        await batchResolverProducer.createJob({
            teamId: team.id,
            queueName: 'hogflow_batch_resolve',
            parentRunId,
            functionId: flow.id,
            state: cappedState,
        })

        resolverWorker = buildResolverConsumer()
        await resolverWorker.start()

        await waitForExpect(() => {
            expect(statusPuts).toHaveLength(1)
        }, 20000)

        expect(statusPuts[0]).toEqual({ status: 'completed' })

        const children = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(children.rows).toHaveLength(0)
    })

    it('persistent fetch failure exhausts MAX_RESOLVER_ATTEMPTS → flips to pendingTerminal=failed and writes status=failed', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()
        const statusPuts: Array<{ status: string }> = []
        let fetchAttempts = 0

        mockInternalFetch.mockImplementation((url: string, opts: any) => {
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            if (url.endsWith('/audience_page')) {
                fetchAttempts += 1
                return Promise.reject(new Error('ClickHouse permanently rejecting the audience query'))
            }
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                statusPuts.push(parseJSON(opts.body) as { status: string })
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('{}'),
                    dump: () => Promise.resolve(),
                })
            }
            return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        })

        const seededState = serializeResolverState({
            batchJobId: parentRunId,
            teamId: team.id,
            hogFlowId: flow.id,
            filters: { properties: [], filter_test_accounts: false },
            variables: {},
            audienceSnapshot: { waitUntil: new Date(Date.now() + 3600 * 1000).toISOString(), ready: true },
            maxAudienceSize: 1000,
            cursor: null,
            totalEnqueued: 0,
            pagesProcessed: 0,
            attempts: MAX_RESOLVER_ATTEMPTS - 1,
            startedAt: new Date().toISOString(),
        })
        await batchResolverProducer.createJob({
            teamId: team.id,
            queueName: HOGFLOW_BATCH_RESOLVE_QUEUE,
            parentRunId,
            functionId: flow.id,
            state: seededState,
        })

        resolverWorker = buildResolverConsumer()
        await resolverWorker.start()

        await waitForExpect(() => {
            expect(statusPuts).toHaveLength(1)
        }, 20000)

        expect(statusPuts[0]).toEqual({ status: 'failed' })
        expect(fetchAttempts).toBe(1)

        const children = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(children.rows).toHaveLength(0)
    })

    it('persistent Django 4xx on terminal write exhausts MAX_RESOLVER_ATTEMPTS → job.fail()', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()
        let putAttempts = 0

        mockInternalFetch.mockImplementation((url: string) => {
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                putAttempts += 1
                return Promise.resolve({
                    status: 404,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('Not Found'),
                    dump: () => Promise.resolve(),
                })
            }
            return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        })

        const pendingState = serializeResolverState({
            batchJobId: parentRunId,
            teamId: team.id,
            hogFlowId: flow.id,
            filters: { properties: [], filter_test_accounts: false },
            variables: {},
            maxAudienceSize: 1000,
            cursor: 'last-cursor',
            totalEnqueued: 5,
            pagesProcessed: 1,
            attempts: MAX_RESOLVER_ATTEMPTS - 1,
            startedAt: new Date().toISOString(),
            pendingTerminal: 'completed',
        })
        await batchResolverProducer.createJob({
            teamId: team.id,
            queueName: HOGFLOW_BATCH_RESOLVE_QUEUE,
            parentRunId,
            functionId: flow.id,
            state: pendingState,
        })

        resolverWorker = buildResolverConsumer()
        await resolverWorker.start()

        await waitForExpect(async () => {
            const r = await cyclotronPool.query<{ status: string }>(
                `SELECT status::text AS status FROM cyclotron_jobs
                 WHERE queue_name = 'hogflow_batch_resolve' AND parent_run_id = $1`,
                [parentRunId]
            )
            expect(r.rows[0]?.status).toBe('failed')
        }, 20000)

        expect(putAttempts).toBe(1)
    })

    it('hard cap: page that would cross maxAudienceSize is truncated before enqueue', async () => {
        const flow = await insertActiveBatchFlow()
        const parentRunId = new UUIDT().toString()
        const personIds = Array.from({ length: 6 }, () => new UUIDT().toString())
        const statusPuts: Array<{ status: string }> = []
        let personPageCalls = 0

        mockInternalFetch.mockImplementation((url: string, opts: any) => {
            if (url.endsWith('/audience_snapshot')) {
                return Promise.resolve(readyAudienceSnapshot())
            }
            if (url.endsWith('/audience_page')) {
                personPageCalls += 1
                const pages = [
                    { users_affected: personIds.slice(0, 3), cursor: 'c1', has_more: true },
                    { users_affected: personIds.slice(3, 6), cursor: 'c2', has_more: true },
                ]
                const page = pages[Math.min(personPageCalls - 1, pages.length - 1)]
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve(JSON.stringify(page)),
                    dump: () => Promise.resolve(),
                })
            }
            if (url.includes('/batch_jobs/') && url.endsWith('/status')) {
                statusPuts.push(parseJSON(opts.body) as { status: string })
                return Promise.resolve({
                    status: 200,
                    headers: {},
                    json: () => Promise.resolve({}),
                    text: () => Promise.resolve('{}'),
                    dump: () => Promise.resolve(),
                })
            }
            return Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        })

        await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/${flow.id}/batch_invocations/${parentRunId}`)
            .send(batchRunBody(4))
            .expect(200)

        resolverWorker = buildResolverConsumer()
        await resolverWorker.start()

        await waitForExpect(() => {
            expect(statusPuts).toHaveLength(1)
        }, 20000)

        expect(statusPuts[0]).toEqual({ status: 'completed' })

        const children = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(children.rows).toHaveLength(4)
    })

    it('invalid resolver state: garbage bytes → job.fail() (not retry)', async () => {
        const parentRunId = new UUIDT().toString()
        const malformedState = Buffer.from(JSON.stringify({ not: 'a valid resolver state' }))
        await batchResolverProducer.createJob({
            teamId: team.id,
            queueName: 'hogflow_batch_resolve',
            parentRunId,
            functionId: new UUIDT().toString(),
            state: malformedState,
        })

        mockInternalFetch.mockImplementation((url: string) =>
            Promise.reject(new Error(`Unexpected internalFetch call to ${url}`))
        )

        resolverWorker = buildResolverConsumer()
        await resolverWorker.start()

        await waitForExpect(async () => {
            const r = await cyclotronPool.query<{ status: string }>(
                `SELECT status::text AS status FROM cyclotron_jobs
                 WHERE queue_name = 'hogflow_batch_resolve' AND parent_run_id = $1`,
                [parentRunId]
            )
            expect(r.rows[0]?.status).toBe('failed')
        }, 20000)

        const children = await cyclotronPool.query(
            `SELECT id FROM cyclotron_jobs WHERE queue_name = 'hogflow' AND parent_run_id = $1`,
            [parentRunId]
        )
        expect(children.rows).toHaveLength(0)
    })
})

describe('Workflows E2E (janitor poison-pill recovery, postgres-v2)', () => {
    jest.setTimeout(30000)

    let hub: Hub
    let kafkaProducer: KafkaProducerWrapper
    let mockProducerObserver: KafkaProducerObserver
    let team: Team
    let cyclotronPool: Pool
    let invocationResults: HogInvocationResultsService
    let janitor: CyclotronV2Janitor | undefined

    beforeAll(() => {
        cyclotronPool = new Pool({ connectionString: CYCLOTRON_NODE_DB_URL })
    })

    afterAll(async () => {
        await cyclotronPool.end()
    })

    beforeEach(async () => {
        MockKafkaProducerWrapper.create = jest.fn((...args) => ActualKafkaProducerWrapper.create(...args))

        await ensureKafkaTopics([...TEST_KAFKA_TOPICS, KAFKA_HOG_INVOCATION_RESULTS])
        await resetTestDatabase()
        await cyclotronPool.query('DELETE FROM cyclotron_jobs')

        hub = await createHub()
        hub.HOG_INVOCATION_RESULTS_ENABLED = true

        kafkaProducer = await ActualKafkaProducerWrapper.create(hub.KAFKA_CLIENT_RACK)
        mockProducerObserver = new KafkaProducerObserver(kafkaProducer)
        team = await getFirstTeam(hub.postgres)
        mockProducerObserver.resetKafkaProducer()

        const deps = createCdpConsumerDeps(hub, kafkaProducer)
        const outputs = createCdpOutputsRegistry().build(deps.cdpProducerRegistry, hub)
        invocationResults = new HogInvocationResultsService(outputs, hub)
    })

    afterEach(async () => {
        await janitor?.stop().catch(() => {})
        janitor = undefined
        await kafkaProducer.disconnect()
        await closeHub(hub)
        mockProducerObserver.resetKafkaProducer()
    })

    function createJanitor(overrides: Record<string, unknown> = {}): CyclotronV2Janitor {
        return new CyclotronV2Janitor(
            {
                pool: { dbUrl: CYCLOTRON_NODE_DB_URL },
                cleanupGraceMs: 0,
                stallTimeoutMs: 1000,
                maxTouchCount: 3,
                ...overrides,
            },
            invocationResults
        )
    }

    async function insertPoisonedHogflowJob(): Promise<string> {
        const id = new UUIDT().toString()
        const state = Buffer.from(
            JSON.stringify({
                state: {
                    event: { uuid: 'evt-poison', distinct_id: 'd-poison' },
                    actionStepCount: 2,
                    variables: {},
                    currentAction: { id: 'wait_condition', startedAtTimestamp: 1 },
                },
            })
        )
        await cyclotronPool.query(
            `INSERT INTO cyclotron_jobs
                (id, team_id, function_id, queue_name, status, priority, scheduled, created,
                 lock_id, last_heartbeat, janitor_touch_count, transition_count, last_transition, state)
             VALUES ($1, $2, $3, 'hogflow', 'running'::CyclotronJobStatus, 0, NOW(), NOW(),
                     $4, NOW() - INTERVAL '5 minutes', 5, 10, NOW(), $5)`,
            [id, team.id, new UUIDT().toString(), new UUIDT().toString(), state]
        )
        return id
    }

    it('records an isolated poison pill as a failed, replayable result and only then deletes it', async () => {
        const id = await insertPoisonedHogflowJob()

        janitor = createJanitor()
        const result = await janitor.runOnce()

        expect(result.poisonedIds).toEqual([id])

        await waitForExpect(() => {
            const rows = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_HOG_INVOCATION_RESULTS)
            expect(rows.some((m: any) => m.value.invocation_id === id)).toBe(true)
        }, 10000)

        const row = mockProducerObserver
            .getProducedKafkaMessagesForTopic(KAFKA_HOG_INVOCATION_RESULTS)
            .find((m: any) => m.value.invocation_id === id)!.value
        expect(row.status).toBe('failed')
        expect(row.function_kind).toBe('hog_flow')
        expect(row.function_id).toBeTruthy()
        expect(row.error_kind).toBe(JANITOR_POISON_PILL_ERROR_KIND)

        const remaining = await cyclotronPool.query('SELECT 1 FROM cyclotron_jobs WHERE id = $1', [id])
        expect(remaining.rowCount).toBe(0)
    })

    it('reverts to legacy mark-failed (records nothing) when recovery is disabled', async () => {
        const id = await insertPoisonedHogflowJob()

        janitor = createJanitor({ poisonRecoveryEnabled: false })
        const result = await janitor.runOnce()

        expect(result.poisonedIds).toEqual([id])
        expect(mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_HOG_INVOCATION_RESULTS)).toHaveLength(0)

        const rows = await cyclotronPool.query('SELECT status FROM cyclotron_jobs WHERE id = $1', [id])
        expect(rows.rowCount).toBe(1)
        expect(rows.rows[0].status).toBe('failed')
    })
})
