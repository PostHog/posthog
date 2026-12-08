// Serial: resets shared Postgres and relies on the reset-created default team.
import { createInMemoryJobQueue, createMockJobQueue } from '../../tests/helpers/mocks/job-queue.mock'
import { kafkaRecordsOn, mockProducer, mockProducerObserver } from '../../tests/helpers/mocks/producer.mock'
import { mockFetch, mockInternalFetch } from '../../tests/helpers/mocks/request.mock'

import { KafkaProducerObserver } from '~/tests/helpers/mocks/producer.spy'

import { Server } from 'http'
import jwt from 'jsonwebtoken'
import { DateTime } from 'luxon'
import { Message } from 'node-rdkafka'
import { createHash, randomBytes, randomUUID } from 'node:crypto'
import { Pool } from 'pg'
import pino from 'pino'
import supertest from 'supertest'
import express from 'ultimate-express'
import { version as uuidVersion } from 'uuid'

import { insertIntakeBatch } from '~/cdp/intake/intake-batch'
import { EncodedIntakeRun, IntakeProducer } from '~/cdp/intake/intake-producer'
import * as intakeMessage from '~/cdp/intake/message'
import { RunIntake, keyedRunId } from '~/cdp/intake/run-intake'
import { CyclotronInputType } from '~/cdp/schema/cyclotron'
import { HogFlow } from '~/cdp/schema/hogflow'
import { decodeJobState } from '~/cdp/services/cyclotron-v2/job-codec'
import { IdempotentJobQueue } from '~/cdp/services/job-queue/job-queue.interface'
import { EncryptedFields } from '~/cdp/utils/encryption-utils'
import { PosthogJwtAudience } from '~/cdp/utils/jwt-utils'
import { ScopedServiceJwt } from '~/cdp/utils/scoped-service-jwt'
import { setupExpressApp } from '~/common/api/router'
import { KAFKA_EMAIL_STATUS } from '~/common/config/kafka-topics'
import { buildIntegerMatcher } from '~/common/config/matchers'
import { KafkaProducerWrapper } from '~/common/kafka/producer'
import { APP_METRICS_OUTPUT } from '~/common/outputs'
import { IngestionOutputMessage } from '~/common/outputs/types'
import { PersonReadRepository } from '~/common/persons/repositories/person-repository'
import { deleteKeysWithPrefix } from '~/common/redis/_tests/redis'
import { RedisV2, createRedisV2PoolFromConfig } from '~/common/redis/redis-v2'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { UUIDT } from '~/common/utils/utils'
import { waitForExpect } from '~/tests/helpers/expectations'

import { createCdpConsumerDeps } from '../../tests/helpers/cdp'
import { setTeamQuotaLimited } from '../../tests/helpers/quota-limits'
import { forSnapshot } from '../../tests/helpers/snapshots'
import {
    createOrganization,
    createTeam,
    fetchPostgresPersonByDistinctId,
    getFirstTeam,
    insertRow,
    resetTestDatabase,
} from '../../tests/helpers/sql'
import { Hub, Team } from '../types'
import { FixtureHogFlowBuilder, SimpleHogFlowRepresentation } from './_tests/builders/hogflow.builder'
import {
    BucketProxy,
    EmailQueueOfOneTest,
    HeldQuery,
    PostgresProxy,
    StoredFile,
    attachmentFile,
    attachmentStoreConfig,
    deliveredTo,
    sesTransportFor,
    uploadAttachment,
} from './_tests/email-delivery-fakes'
import { HOG_EXAMPLES, HOG_FILTERS_EXAMPLES, HOG_INPUTS_EXAMPLES } from './_tests/examples'
import { startFakeSes } from './_tests/fake-ses'
import {
    insertHogFunction as _insertHogFunction,
    createHogFunction,
    insertHogFunctionTemplate,
    insertIntegration,
} from './_tests/fixtures'
import { insertHogFlow as _insertHogFlow, hideHogFlowsFromReplica } from './_tests/fixtures-hogflows'
import { CdpApi } from './cdp-api'
import { getDefaultCdpConfig } from './config'
import { CdpConsumerBaseDeps } from './consumers/cdp-base.consumer'
import { CdpCyclotronWorkerEmail } from './consumers/cdp-cyclotron-worker-email.consumer'
import { posthogFilterOutPlugin } from './legacy-plugins/_transformations/posthog-filter-out-plugin/template'
import { CyclotronV2Manager, CyclotronV2Worker } from './services/cyclotron-v2'
import { openSealedState, v2JobToInvocation } from './services/cyclotron-v2/job-codec'
import { CyclotronV2IdempotentJobInit, CyclotronV2JobProducer } from './services/cyclotron-v2/types'
import { requestFingerprint } from './services/hogflows/idempotency-keys'
import {
    ATTACHMENT_CONTENT_ID_MAX_LENGTH,
    ATTACHMENT_CONTENT_TYPE_MAX_LENGTH,
    ATTACHMENT_FILENAME_MAX_LENGTH,
    transactionalEmailRequestsTotal,
    transactionalEmailStageDurationMs,
} from './services/hogflows/transactional-email'
import { BATCH_PUBLISH_DEADLINE_MS } from './services/hogflows/transactional-email-batch'
import {
    TRANSACTIONAL_PUSH_TEAM_REQUESTS_PER_MINUTE,
    TransactionalPushRequest,
    pushStepDigestOf,
    transactionalPushFingerprints,
    transactionalPushMacs,
} from './services/hogflows/transactional-push'
import { FINGERPRINT_PURPOSE } from './services/hogflows/transactional-sends'
import { CyclotronJobQueuePostgresV2 } from './services/job-queue/job-queue-postgres-v2'
import { SEND_NEEDS_FILES_FOR_MS } from './services/messaging/attachment-horizon'
import {
    ATTACHMENT_LIFETIME_MS,
    DAY_MS,
    S3AttachmentStore,
    buildAttachmentStore,
} from './services/messaging/attachment-store'
import {
    ATTACHMENT_VERIFICATION_DEADLINE_MS,
    AttachmentUploads,
    createEmailAttachmentsValkeyPool,
} from './services/messaging/attachment-uploads'
import { SuppressionLookupError } from './services/messaging/email-suppression.service'
import { UTM_VALUE_LIMIT_CHARS } from './services/messaging/helpers/utm'
import { InFlightRegistry } from './services/messaging/in-flight-registry'
import { MESSAGE_MAX_BYTES, estimateMessageBytes } from './services/messaging/message-estimate'
import { sandboxEventsCapturedInMemory } from './services/messaging/sandbox/_tests/captured-analytics'
import { useSandboxWorld } from './services/messaging/sandbox/_tests/sandbox-world'
import { SandboxEmailEvents } from './services/messaging/sandbox/sandbox-email-events'
import { sandboxEmailTestRouter } from './services/messaging/sandbox/sandbox-email-test-route'
import {
    HOG_FLOW_VERSION_APP_SOURCE,
    versionedAppSourceId,
} from './services/monitoring/hog-function-monitoring.service'
import { BASE_REDIS_KEY, HogWatcherState } from './services/monitoring/hog-watcher.service'
import { template as emailTemplate } from './templates/_destinations/email/email.template'
import { template as slackDmTeamMemberTemplate } from './templates/_destinations/posthog_workflows/posthog-slack-dm-team-member.template'
import { compileHog } from './templates/compiler'
import { CYCLOTRON_QUEUE_ROLES, CyclotronJobInvocation, HogFunctionInvocationGlobals, HogFunctionType } from './types'
import { EMAIL_BODY_TAG_LIMIT, LIQUID_RENDER_LIMIT_MS } from './utils/liquid'

// Email MX validation runs on every email send, so without a mock the test-panel
// email tests would do live DNS lookups for their fixture recipients (and
// example.com publishes a null MX, which validation correctly blocks). Resolve
// everything as deliverable — validation behavior is covered by
// email-validation.service.test.ts.
jest.mock('node:dns/promises', () => ({
    Resolver: jest.fn().mockImplementation(() => ({
        resolveMx: jest.fn().mockResolvedValue([{ exchange: 'mx.example.com', priority: 10 }]),
        resolve4: jest.fn().mockResolvedValue(['1.2.3.4']),
        resolve6: jest.fn().mockResolvedValue([]),
    })),
}))

const fakeJobProducer = (overrides: Partial<CyclotronV2JobProducer> = {}): CyclotronV2JobProducer => ({
    createJob: jest.fn(),
    countInFlightJobs: jest.fn(),
    rescheduleParkedJobs: jest.fn(),
    cancelJobs: jest.fn(),
    resumeParkedSteps: jest.fn(),
    resumeParkedBatchResolver: jest.fn(),
    cancelUnclaimed: jest.fn(),
    rescheduleUnclaimed: jest.fn(),
    disconnect: jest.fn().mockResolvedValue(undefined),
    ...overrides,
})

const emittedLogLines = (): { lines: string[]; stop: () => void } => {
    const target = logger as unknown as { pino: pino.Logger }
    const original = target.pino
    const lines: string[] = []
    target.pino = pino({ level: 'debug' }, { write: (line: string) => void lines.push(line) })
    return {
        lines,
        stop: () => {
            target.pino = original
        },
    }
}
describe('CDP API', () => {
    let hub: Hub
    let cdpDeps: CdpConsumerBaseDeps
    let team: Team
    let app: express.Application
    let server: Server
    let api: CdpApi
    let hogFunction: HogFunctionType
    let hogFunctionMultiFetch: HogFunctionType

    const globals: Partial<HogFunctionInvocationGlobals> = {
        groups: {},
        person: {
            id: '123',
            name: 'Jane Doe',
            url: 'https://example.com/person/123',
            properties: {
                email: 'example@posthog.com',
            },
        },
        event: {
            uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
            event: '$pageview',
            elements_chain: '',
            distinct_id: '123',
            timestamp: '2021-09-28T14:00:00Z',
            url: 'https://example.com/events/b3a1fe86-b10c-43cc-acaf-d208977608d0/2021-09-28T14:00:00Z',
            properties: {
                $lib_version: '1.0.0',
            },
        },
    }

    const insertHogFunction = async (hogFunction: Partial<HogFunctionType>) => {
        const item = await _insertHogFunction(hub.postgres, team.id, hogFunction)
        // Trigger the reload that django would do
        api['hogFunctionManager']['onHogFunctionsReloaded'](team.id, [item.id])
        return item
    }

    const insertHogFlow = async (hogFlow: Partial<HogFlow>) => {
        const item = await _insertHogFlow(hub.postgres, { team_id: team.id, ...hogFlow } as HogFlow)
        // Trigger the reload that django would do
        api['hogFlowManager']['onHogFlowsReloaded'](team.id, [item.id])
        return item
    }

    const observeKafka = (): (() => Record<string, any>[]) => {
        const outputs = api['transactionalEmail']['emailStatusService']['outputs']['outputs'] as unknown as Record<
            string,
            { producer: KafkaProducerWrapper }
        >
        const observers = [...new Set(Object.values(outputs).map((output) => output.producer))].map(
            (producer) => new KafkaProducerObserver(producer)
        )
        observers.forEach((observer) => observer.resetKafkaProducer())
        return () =>
            observers.flatMap((observer) => observer.getProducedKafkaMessages().map((message) => message.value))
    }

    beforeAll(async () => {
        // Reset before caching the team: without this, getFirstTeam picks up
        // whatever team the previous suite left with the lowest id, and every
        // beforeEach reset then deletes it — inserts against the cached team
        // id fail on the team FK.
        await resetTestDatabase()
        hub = await createHub({
            SITE_URL: 'http://localhost:8000',
        })
        hub.CDP_GOOGLE_ADWORDS_DEVELOPER_TOKEN = 'ADWORDS_TOKEN'
        team = await getFirstTeam(hub.postgres)

        cdpDeps = createCdpConsumerDeps(hub)
        api = new CdpApi(
            hub,
            { ...cdpDeps, emailAttachmentsValkey: createEmailAttachmentsValkeyPool(hub) },
            {
                hogQueue: createMockJobQueue(),
                hogflowQueue: createMockJobQueue(),
            }
        )
        app = setupExpressApp()
        app.use('/', api.router())
        server = app.listen(0, () => {})
    })

    beforeEach(async () => {
        await resetTestDatabase()

        mockFetch.mockClear()

        hogFunction = await insertHogFunction({
            name: 'test hog function',
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
        })

        hogFunctionMultiFetch = await insertHogFunction({
            name: 'test hog function multi fetch',
            ...HOG_EXAMPLES.recursive_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
        })
    })

    afterAll(async () => {
        server.close()
        await closeHub(hub)
    })

    it('errors if missing hog function', async () => {
        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${new UUIDT().toString()}/invocations`)
            .send({ globals })

        expect(res.status).toEqual(404)
    })

    it('errors if missing team', async () => {
        const res = await supertest(app)
            .post(`/api/projects/${new UUIDT().toString()}/hog_functions/${hogFunction.id}/invocations`)
            .send({ globals })

        expect(res.status).toEqual(404)
    })

    it.each([
        ['nothing at all', {}],
        ['an empty clickhouse_event', { clickhouse_event: {} }],
        ['a clickhouse_event with no timestamp', { clickhouse_event: { event: '$pageview' } }],
        ['a clickhouse_event with a numeric timestamp', { clickhouse_event: { event: '$pageview', timestamp: 1 } }],
        [
            'a clickhouse_event with an unparseable timestamp',
            { clickhouse_event: { event: '$pageview', timestamp: 'not-a-date' } },
        ],
    ])('errors if the body carries %s', async (_name, body) => {
        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send(body)

        expect(res.status).toEqual(400)
        expect(res.body).toEqual({
            error: 'Missing event',
        })
    })

    it.each([
        ['has a timestamp but no event name', {}],
        [
            'carries its JSON columns as objects',
            {
                event: '$pageview',
                person_id: new UUIDT().toString(),
                properties: { $current_url: 'https://example.com' },
                person_properties: { email: 'test@example.com' },
            },
        ],
    ])('still converts a clickhouse_event that %s', async (_name, fields) => {
        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send({
                clickhouse_event: { uuid: new UUIDT().toString(), timestamp: '2021-09-28 14:00:00.000', ...fields },
                mock_async_functions: true,
            })

        expect(res.status).toEqual(200)
    })

    it('uses the given globals when clickhouse_event carries no event', async () => {
        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send({ globals, clickhouse_event: {}, mock_async_functions: true })

        expect(res.status).toEqual(200)
        expect(res.body.errors).toEqual([])
    })

    it.each([
        ['hog function', () => `hog_functions/${hogFunction.id}`, 'Received invocation', 200],
        ['hog flow', () => 'hog_flows/new', 'Received hogflow invocation', undefined],
    ])('keeps event data out of the received %s invocation log', async (_name, path, message, expectedStatus) => {
        const sentinel = `sample-value-${randomUUID()}`
        const emitted = emittedLogLines()
        let res: supertest.Response
        try {
            res = await supertest(app)
                .post(`/api/projects/${hogFunction.team_id}/${path()}/invocations`)
                .send({
                    globals: { ...globals, event: { ...globals.event, properties: { email: sentinel } } },
                    clickhouse_event: { event: '$exception', properties: JSON.stringify({ email: sentinel }) },
                    mock_async_functions: true,
                })
        } finally {
            emitted.stop()
        }

        if (expectedStatus) {
            expect(res.status).toEqual(expectedStatus)
        }
        expect(emitted.lines.some((line) => String(parseJSON(line).msg).endsWith(message))).toBe(true)
        expect(emitted.lines.join('')).not.toContain(sentinel)
    })

    it.each([
        ['hog function', 'one line', () => `hog_functions/${hogFunction.id}`, (s: string) => s],
        ['hog flow', 'one line', () => 'hog_flows/new', (s: string) => s],
        ['hog function', 'several lines', () => `hog_functions/${hogFunction.id}`, (s: string) => `x\n${s}`],
        ['hog flow', 'several lines', () => 'hog_flows/new', (s: string) => `x\n${s}`],
    ])(
        'keeps event data out of the error log when a %s test event is malformed on %s',
        async (_name, _shape, path, payload) => {
            const sentinel = `x${randomUUID().slice(0, 7)}`
            const emitted = emittedLogLines()
            let res: supertest.Response
            try {
                res = await supertest(app)
                    .post(`/api/projects/${hogFunction.team_id}/${path()}/invocations`)
                    .send({
                        clickhouse_event: {
                            event: '$exception',
                            timestamp: '2021-09-28 14:00:00.000',
                            properties: payload(sentinel),
                        },
                        mock_async_functions: true,
                    })
            } finally {
                emitted.stop()
            }

            expect(res.status).toEqual(500)
            expect(JSON.stringify(res.body)).toContain(sentinel)
            expect(emitted.lines.some((line) => String(parseJSON(line).msg).endsWith('Test invocation failed'))).toBe(
                true
            )
            expect(emitted.lines.join('')).not.toContain(sentinel)
        }
    )

    it("does not error if hog function is 'new'", async () => {
        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/new/invocations`)
            .send({ globals })

        expect(res.status).toEqual(400)
    })

    it('can invoke a function via the API with mocks', async () => {
        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send({ globals, mock_async_functions: true })

        expect(res.status).toEqual(200)
        expect(res.body.errors).toEqual([])
        expect(res.body.logs.map((log: any) => log.message).slice(0, -1)).toMatchInlineSnapshot(`
            [
              "Async function 'fetch' was mocked with arguments:",
              "fetch('https://example.com/posthog-webhook', {
              "headers": {
                "version": "v=1.0.0"
              },
              "body": {
                "event": {
                  "uuid": "b3a1fe86-b10c-43cc-acaf-d208977608d0",
                  "event": "$pageview",
                  "elements_chain": "",
                  "distinct_id": "123",
                  "timestamp": "2021-09-28T14:00:00Z",
                  "url": "https://example.com/events/b3a1fe86-b10c-43cc-acaf-d208977608d0/2021-09-28T14:00:00Z",
                  "properties": {
                    "$lib_version": "1.0.0"
                  }
                },
                "groups": {},
                "nested": {
                  "foo": "https://example.com/events/b3a1fe86-b10c-43cc-acaf-d208977608d0/2021-09-28T14:00:00Z"
                },
                "person": {
                  "id": "123",
                  "name": "Jane Doe",
                  "url": "https://example.com/person/123",
                  "properties": {
                    "email": "example@posthog.com"
                  }
                },
                "event_url": "https://example.com/events/b3a1fe86-b10c-43cc-acaf-d208977608d0/2021-09-28T14:00:00Z-test"
              },
              "method": "POST"
            })",
              "Fetch response:, {"status":200,"body":{}}",
            ]
        `)
    })

    it('keeps the server project when the request globals carry a different one', async () => {
        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send({
                globals: {
                    ...globals,
                    project: { id: 999, name: 'Placeholder', url: 'https://example.com/project/999' },
                },
                mock_async_functions: true,
                configuration: {
                    inputs: {
                        ...hogFunction.inputs,
                        body: {
                            value: { project_url: '{project.url}' },
                            bytecode: { project_url: ['_H', 1, 32, 'url', 32, 'project', 1, 2] },
                        },
                    },
                },
            })

        expect(res.status).toEqual(200)
        expect(res.body.errors).toEqual([])
        const fetchLog = res.body.logs.map((log: any) => log.message).join('\n')
        expect(fetchLog).toContain(`"project_url": "http://localhost:8000/project/${team.id}"`)
        expect(fetchLog).not.toContain('/project/999')
    })

    it('can invoke a function via the API with real fetch', async () => {
        mockFetch.mockImplementationOnce(() =>
            Promise.resolve({
                status: 201,
                headers: { 'Content-Type': 'application/json' },
                json: () => Promise.resolve({ real: true }),
                text: () => Promise.resolve(JSON.stringify({ real: true })),
                dump: () => Promise.resolve(),
            })
        )

        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send({ globals, mock_async_functions: false })

        expect(res.status).toEqual(200)
        expect(res.body).toMatchObject({
            errors: [],
            request_origins: ['https://example.com'],
            logs: [
                {
                    level: 'info',
                    message: 'Fetch response:, {"status":201,"body":{"real":true}}',
                },
                {
                    level: 'debug',
                    message: expect.stringContaining('Function completed in'),
                },
            ],
        })
    })

    it('function will return skipped if no invocations', async () => {
        mockFetch.mockImplementationOnce(() =>
            Promise.resolve({
                status: 201,
                headers: { 'Content-Type': 'application/json' },
                json: () => Promise.resolve({ real: true }),
                text: () => Promise.resolve(JSON.stringify({ real: true })),
                dump: () => Promise.resolve(),
            })
        )

        hogFunction = await insertHogFunction({
            name: 'test hog function',
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.elements_text_filter,
        })

        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send({ globals, mock_async_functions: false })

        expect(res.status).toEqual(200)

        expect(res.body.status).toMatchInlineSnapshot(`"skipped"`)

        expect(res.body).toMatchObject({
            errors: [],
            logs: [
                {
                    level: 'info',
                    message: 'Mapping trigger not matching filters was ignored.',
                },
            ],
        })
    })

    it('can invoke a function with multiple fetches', async () => {
        mockFetch.mockImplementation(() =>
            Promise.resolve({
                status: 201,
                headers: { 'Content-Type': 'application/json' },
                json: () => Promise.resolve({ real: true }),
                text: () => Promise.resolve(JSON.stringify({ real: true })),
                dump: () => Promise.resolve(),
            })
        )
        const res = await supertest(app)
            .post(
                `/api/projects/${hogFunctionMultiFetch.team_id}/hog_functions/${hogFunctionMultiFetch.id}/invocations`
            )
            .send({ globals, mock_async_functions: false })

        expect(res.body.errors).toMatchInlineSnapshot(`
            [
              "Exceeded maximum number of async steps: 5",
            ]
        `)

        expect(mockFetch).toHaveBeenCalledTimes(5)
        expect(res.body).toMatchObject({
            logs: [
                {
                    level: 'error',
                    message: expect.stringContaining('Error executing function'),
                },
            ],
        })
    })

    it('includes enriched values in the request', async () => {
        mockFetch.mockImplementationOnce(() => {
            return Promise.resolve({
                status: 201,
                headers: { 'Content-Type': 'application/json' },
                json: () => Promise.resolve({ real: true }),
                text: () => Promise.resolve(JSON.stringify({ real: true })),
                dump: () => Promise.resolve(),
            })
        })

        hogFunction = await insertHogFunction({
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_google_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
        })

        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send({ globals, mock_async_functions: false })

        expect(mockFetch).toHaveBeenCalledWith(
            'https://googleads.googleapis.com/',
            expect.objectContaining({
                headers: expect.objectContaining({
                    'developer-token': 'ADWORDS_TOKEN',
                }),
            })
        )

        expect(res.status).toEqual(200)
        expect(res.body).toMatchObject({
            logs: [
                {
                    level: 'info',
                    message: 'Fetch response:, {"status":201,"body":{"real":true}}',
                },
                {
                    level: 'debug',
                    message: expect.stringContaining('Function completed in'),
                },
            ],
        })
    })

    it('doesnt include enriched values in the mock response', async () => {
        hogFunction = await insertHogFunction({
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_google_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
        })

        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send({ globals, mock_async_functions: true })

        expect(res.status).toEqual(200)
        expect(res.body).toMatchObject({
            logs: [
                {
                    level: 'info',
                    message: "Async function 'fetch' was mocked with arguments:",
                },
                {
                    level: 'info',
                    message: expect.not.stringContaining('developer-token'),
                },
                {
                    level: 'info',
                    message: 'Fetch response:, {"status":200,"body":{}}',
                },
                {
                    level: 'debug',
                    message: expect.stringContaining('Function completed in '),
                },
            ],
        })
    })

    it('handles mappings', async () => {
        const hogFunction = await insertHogFunction({
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            mappings: [
                {
                    // Filters for pageview or autocapture
                    ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                },
                {
                    // No filters so should match all events
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                },
                {
                    // Broken filters so shouldn't match
                    ...HOG_FILTERS_EXAMPLES.broken_filters,
                },
            ],
        })

        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send({ globals, mock_async_functions: true })

        expect(res.status).toEqual(200)

        const minimalLogs = res.body.logs.map((log: any) => ({
            level: log.level,
            message: log.message,
        }))

        expect(res.body.status).toMatchInlineSnapshot(`"success"`)

        expect(minimalLogs).toMatchObject([
            { level: 'info', message: 'Mapping trigger not matching filters was ignored.' },
            {
                level: 'error',
                message:
                    'Error filtering event b3a1fe86-b10c-43cc-acaf-d208977608d0: Invalid HogQL bytecode, stack is empty, can not pop',
            },
            {
                level: 'info',
                message: "Async function 'fetch' was mocked with arguments:",
            },
            {
                level: 'info',
                message: expect.stringContaining("fetch('"),
            },
            {
                level: 'info',
                message: 'Fetch response:, {"status":200,"body":{}}',
            },
            {
                level: 'debug',
                message: expect.stringContaining('Function completed in '),
            },
        ])
    })

    it('doesnt include enriched values in the mock response', async () => {
        hogFunction = await insertHogFunction({
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_google_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
        })

        const res = await supertest(app)
            .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
            .send({ globals, mock_async_functions: true })

        expect(res.status).toEqual(200)

        expect(res.body.status).toMatchInlineSnapshot(`"success"`)

        expect(res.body.logs.map((log: any) => log.message).slice(0, -1)).toMatchInlineSnapshot(`
            [
              "Async function 'fetch' was mocked with arguments:",
              "fetch('https://googleads.googleapis.com/', {
              "headers": {
                "version": "v=1.0.0"
              },
              "body": {
                "event": {
                  "uuid": "b3a1fe86-b10c-43cc-acaf-d208977608d0",
                  "event": "$pageview",
                  "elements_chain": "",
                  "distinct_id": "123",
                  "timestamp": "2021-09-28T14:00:00Z",
                  "url": "https://example.com/events/b3a1fe86-b10c-43cc-acaf-d208977608d0/2021-09-28T14:00:00Z",
                  "properties": {
                    "$lib_version": "1.0.0"
                  }
                },
                "groups": {},
                "nested": {
                  "foo": "https://example.com/events/b3a1fe86-b10c-43cc-acaf-d208977608d0/2021-09-28T14:00:00Z"
                },
                "person": {
                  "id": "123",
                  "name": "Jane Doe",
                  "url": "https://example.com/person/123",
                  "properties": {
                    "email": "example@posthog.com"
                  }
                },
                "event_url": "https://example.com/events/b3a1fe86-b10c-43cc-acaf-d208977608d0/2021-09-28T14:00:00Z-test"
              },
              "method": "POST"
            })",
              "Fetch response:, {"status":200,"body":{}}",
            ]
        `)
    })

    it('redacts secret input values in mocked async function logs', async () => {
        const SECRET_TOKEN = 'super-secret-bearer-token-xyz'

        const hogFunctionWithSecret = await insertHogFunction({
            name: 'test hog function with secret in headers',
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            inputs_schema: [
                { key: 'url', type: 'string', label: 'URL', secret: false, required: true },
                { key: 'access_token', type: 'string', label: 'Access token', secret: true, required: true },
                {
                    key: 'method',
                    type: 'choice',
                    label: 'HTTP Method',
                    secret: false,
                    choices: [
                        { label: 'POST', value: 'POST' },
                        { label: 'GET', value: 'GET' },
                    ],
                    required: true,
                },
                { key: 'headers', type: 'dictionary', label: 'Headers', secret: false, required: false },
                { key: 'body', type: 'json', label: 'Body', secret: false, required: true },
            ],
            inputs: {
                url: { value: 'https://example.com/posthog-webhook' },
                access_token: { value: SECRET_TOKEN },
                method: { value: 'POST' },
                headers: { value: { Authorization: `Bearer ${SECRET_TOKEN}` } },
                body: { value: {} },
            },
        })

        const res = await supertest(app)
            .post(
                `/api/projects/${hogFunctionWithSecret.team_id}/hog_functions/${hogFunctionWithSecret.id}/invocations`
            )
            .send({ globals, mock_async_functions: true })

        expect(res.status).toEqual(200)
        expect(res.body.errors).toEqual([])

        const allLogText = res.body.logs.map((log: any) => log.message).join('\n')
        expect(allLogText).not.toContain(SECRET_TOKEN)
        // Confirm the sanitization path actually ran rather than the test passing by virtue of
        // no fetch log being emitted at all.
        expect(allLogText).toContain('***REDACTED***')
    })

    it('returns every claim of a workflow email preferences token', async () => {
        const token = api['recipientTokensService'].generatePreferencesToken(
            { team_id: team.id, identifier: 'recipient@example.com' },
            {
                appSourceId: 'flow-1',
                instanceId: 'action-1',
                workflowId: 'flow-1',
                invocationId: 'run-1',
                workflowVersion: 3,
            }
        )

        const res = await supertest(app).get(`/api/messaging/validate_preferences_token/${token}`)

        expect(res.status).toEqual(200)
        expect(res.body).toEqual({
            valid: true,
            team_id: team.id,
            identifier: 'recipient@example.com',
            app_source_id: 'flow-1',
            instance_id: 'action-1',
            workflow_id: 'flow-1',
            invocation_id: 'run-1',
            workflow_version: 3,
        })
    })

    describe('transformations', () => {
        let configuration: HogFunctionType

        beforeEach(() => {
            configuration = createHogFunction({
                type: 'transformation',
                name: posthogFilterOutPlugin.template.name,
                template_id: 'plugin-posthog-filter-out-plugin',
                inputs: {
                    eventsToDrop: {
                        value: 'drop me',
                    },
                },
                team_id: team.id,
                enabled: true,
                hog: posthogFilterOutPlugin.template.code,
                inputs_schema: posthogFilterOutPlugin.template.inputs_schema,
            })
        })

        it('processes transformations and returns the result if not null', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${hogFunction.team_id}/hog_functions/new/invocations`)
                .send({ globals, mock_async_functions: true, configuration })

            expect(res.status).toEqual(200)

            expect(res.body.logs.map((log: any) => log.message)).toMatchInlineSnapshot(`[]`)

            expect(forSnapshot(res.body.result)).toMatchInlineSnapshot(`
                {
                  "distinct_id": "123",
                  "elements_chain": "",
                  "event": "$pageview",
                  "ip": null,
                  "now": "",
                  "properties": {
                    "$lib_version": "1.0.0",
                  },
                  "site_url": "http://localhost:8000/project/2",
                  "team_id": 2,
                  "timestamp": "2021-09-28T14:00:00Z",
                  "url": "https://example.com/events/<REPLACED-UUID-0>/2021-09-28T14:00:00Z",
                  "uuid": "<REPLACED-UUID-0>",
                }
            `)
        })

        it('processes transformations and returns the result if null', async () => {
            globals.event!.event = 'drop me'

            const res = await supertest(app)
                .post(`/api/projects/${hogFunction.team_id}/hog_functions/new/invocations`)
                .send({ globals, mock_async_functions: true, configuration })

            expect(res.status).toEqual(200)
            expect(res.body.logs.map((log: any) => log.message)).toMatchInlineSnapshot(`[]`)
            expect(res.body.result).toMatchInlineSnapshot(`null`)
        })
    })

    describe('log transformations', () => {
        let configuration: HogFunctionType

        const logRecordGlobals = {
            record: {
                body: 'login ok password=hunter2',
                severity_text: 'info',
                severity_number: 9,
                service_name: 'payments-api',
                attributes: { 'http.method': 'POST' },
                resource_attributes: { 'k8s.namespace.name': 'payments' },
            },
        }

        beforeEach(async () => {
            const hog = `
                let r := record
                if (r.severity_text == 'debug') {
                    return null
                }
                if (r.body != null) {
                    r.body := replaceAll(r.body, inputs.needle, '[REDACTED]')
                }
                r.attributes.transformed := 'true'
                return r
            `
            configuration = createHogFunction({
                type: 'transformation_log',
                name: 'Test log transformation',
                team_id: team.id,
                enabled: true,
                hog,
                bytecode: await compileHog(hog),
                inputs: { needle: { value: 'hunter2' } },
            })
        })

        it('transforms a mock log record', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_functions/new/invocations`)
                .send({ globals: logRecordGlobals, configuration })

            expect(res.status).toEqual(200)
            expect(res.body.status).toEqual('success')
            expect(res.body.errors).toEqual([])
            expect(res.body.result.body).toEqual('login ok password=[REDACTED]')
            expect(res.body.result.severity_text).toEqual('info')
            expect(res.body.result.attributes).toEqual({ 'http.method': 'POST', transformed: 'true' })
        })

        it('returns null result when the record is dropped', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_functions/new/invocations`)
                .send({
                    globals: { record: { ...logRecordGlobals.record, severity_text: 'debug' } },
                    configuration,
                })

            expect(res.status).toEqual(200)
            expect(res.body.status).toEqual('success')
            expect(res.body.result).toEqual(null)
            expect(res.body.logs.map((log: any) => log.message)).toContain('Record dropped by transformation.')
        })

        it('returns 400 when the record global is missing', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_functions/new/invocations`)
                .send({ globals: {}, configuration })

            expect(res.status).toEqual(400)
            expect(res.body.error).toEqual('Missing record')
        })

        it('reports a malformed return value as an error', async () => {
            // Returning a non-record, non-null value is a customer mistake the endpoint must surface
            const hog = `return 42`
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_functions/new/invocations`)
                .send({
                    globals: logRecordGlobals,
                    configuration: { ...configuration, hog, bytecode: await compileHog(hog) },
                })

            expect(res.status).toEqual(200)
            expect(res.body.status).toEqual('error')
            expect(res.body.errors.length).toBeGreaterThan(0)
        })

        it('captures print output from the transformation', async () => {
            const hog = `
                print('inspecting', record.service_name)
                return record
            `
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_functions/new/invocations`)
                .send({
                    globals: logRecordGlobals,
                    configuration: { ...configuration, hog, bytecode: await compileHog(hog) },
                })

            expect(res.status).toEqual(200)
            expect(res.body.status).toEqual('success')
            expect(res.body.logs.map((log: any) => log.message)).toContain('inspecting, payments-api')
        })
    })

    describe('hog function states', () => {
        beforeEach(async () => {
            jest.spyOn(hub.teamManager, 'getTeam').mockResolvedValue(team)
            const redis = createRedisV2PoolFromConfig({
                connection: hub.CDP_REDIS_HOST
                    ? {
                          url: hub.CDP_REDIS_HOST,
                          options: { port: hub.CDP_REDIS_PORT, password: hub.CDP_REDIS_PASSWORD },
                      }
                    : { url: hub.REDIS_URL },
                poolMinSize: hub.REDIS_POOL_MIN_SIZE,
                poolMaxSize: hub.REDIS_POOL_MAX_SIZE,
            })
            await deleteKeysWithPrefix(redis, BASE_REDIS_KEY)
        })

        afterAll(() => {
            jest.restoreAllMocks()
        })

        it('returns the states of all hog functions', async () => {
            await api['hogWatcher'].forceStateChange(hogFunction, HogWatcherState.degraded)
            await api['hogWatcher'].forceStateChange(hogFunctionMultiFetch, HogWatcherState.disabled)

            const res = await supertest(app).get('/api/hog_functions/states')
            expect(res.status).toEqual(200)
            expect(res.body).toEqual({
                results: [
                    {
                        function_enabled: true,
                        function_id: hogFunctionMultiFetch.id,
                        function_name: 'test hog function multi fetch',
                        function_team_id: hogFunctionMultiFetch.team_id,
                        function_type: 'destination',
                        state: 'disabled',
                        state_numeric: 3,
                        tokens: 10000,
                    },
                    {
                        function_enabled: true,
                        function_id: hogFunction.id,
                        function_name: 'test hog function',
                        function_team_id: hogFunction.team_id,
                        function_type: 'destination',
                        state: 'degraded',
                        state_numeric: 2,
                        tokens: 10000,
                    },
                ],
                total: 2,
            })
        })
    })

    describe('body size limits', () => {
        const largePayload = 'x'.repeat(600 * 1024)

        it('accepts large payloads on hog function invocations endpoint', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${hogFunction.team_id}/hog_functions/${hogFunction.id}/invocations`)
                .send({ globals, mock_async_functions: true, configuration: { large_field: largePayload } })

            expect(res.status).toEqual(200)
        })

        it('accepts large payloads on hog flow invocations endpoint', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${hogFunction.team_id}/hog_flows/new/invocations`)
                .send({ globals, mock_async_functions: true, configuration: { large_field: largePayload } })

            // 400 from missing flow config, not 413/500 from body size
            expect(res.status).not.toEqual(413)
            expect(res.status).not.toEqual(500)
        })

        it('rejects large payloads on public webhooks endpoint', async () => {
            const res = await supertest(app).post('/public/webhooks/test-webhook').send({ large_field: largePayload })

            expect(res.status).toEqual(413)
            expect(res.body).toEqual({ error: 'Request entity too large' })
        })
    })

    describe('with test invocations turned off', () => {
        let disabledApp: express.Application
        let disabledServer: Server

        beforeEach(() => {
            const disabledApi = new CdpApi(
                { ...hub, CDP_API_TEST_INVOCATIONS_DISABLED: true },
                { ...cdpDeps, emailAttachmentsValkey: createEmailAttachmentsValkeyPool(hub) },
                { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() }
            )
            disabledApp = setupExpressApp()
            disabledApp.use('/', disabledApi.router())
            disabledServer = disabledApp.listen(0, () => {})
        })

        afterEach(() => {
            disabledServer.close()
        })

        it.each([
            ['a saved hog function', () => `hog_functions/${hogFunction.id}`],
            ['an unsaved hog function', () => 'hog_functions/new'],
            ['an unsaved hog flow', () => 'hog_flows/new'],
        ])('refuses to test %s without running it', async (_name, path) => {
            const res = await supertest(disabledApp)
                .post(`/api/projects/${team.id}/${path()}/invocations`)
                .send({ globals, mock_async_functions: false, configuration: {} })

            expect(res.status).toEqual(503)
            expect(res.body).toEqual({
                error: 'Testing is turned off for now. Try again later. Saved functions and workflows still run.',
            })
            expect(mockFetch).not.toHaveBeenCalled()
        })
    })

    describe('hogflow invocation groups', () => {
        const resolvedGroup = {
            id: 'org-1',
            type: 'organization',
            index: 0,
            url: 'http://localhost:8000/groups/0/org-1',
            properties: { plan: 'enterprise' },
        }

        const groupGlobals: Partial<HogFunctionInvocationGlobals> = {
            ...globals,
            groups: {},
            event: {
                ...globals.event!,
                properties: { $groups: { organization: 'org-1' } },
            },
        }

        let executeSpy: jest.SpyInstance
        let getGroupsSpy: jest.SpyInstance

        beforeEach(() => {
            executeSpy = jest.spyOn(api['hogFlowExecutor'], 'executeCurrentAction').mockImplementation(((
                invocation: any
            ) =>
                Promise.resolve({
                    invocation,
                    error: null,
                    logs: [],
                    execResult: null,
                })) as any)
            getGroupsSpy = jest
                .spyOn(api['groupsManager'], 'getGroupsForEvent')
                .mockResolvedValue({ organization: resolvedGroup })
        })

        afterEach(() => {
            executeSpy.mockRestore()
            getGroupsSpy.mockRestore()
        })

        it('resolves groups from the event when none are provided', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
                .send({ globals: groupGlobals, mock_async_functions: true, configuration: {} })

            expect(res.status).toEqual(200)
            expect(getGroupsSpy).toHaveBeenCalledWith(
                team.id,
                expect.objectContaining({ $groups: { organization: 'org-1' } }),
                expect.stringContaining(`/project/${team.id}`)
            )
            // Resolved groups flow into filterGlobals so conditional branches can evaluate them
            const invocation = executeSpy.mock.calls[0][0]
            expect(invocation.filterGlobals.group_0).toEqual({ properties: { plan: 'enterprise' } })
            expect(invocation.filterGlobals.$group_0).toEqual('org-1')
        })

        it('does not override groups provided in the payload', async () => {
            const providedGroups = {
                organization: { ...resolvedGroup, id: 'org-provided', properties: { plan: 'startup' } },
            }
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
                .send({
                    globals: { ...groupGlobals, groups: providedGroups },
                    mock_async_functions: true,
                    configuration: {},
                })

            expect(res.status).toEqual(200)
            expect(getGroupsSpy).not.toHaveBeenCalled()
            const invocation = executeSpy.mock.calls[0][0]
            expect(invocation.filterGlobals.$group_0).toEqual('org-provided')
        })
    })

    describe('hogflow trigger test invocations', () => {
        const accountPropertyChangedFlowConfiguration = {
            id: 'account-property-changed-flow',
            team_id: 0,
            name: 'Account property changed flow',
            actions: [
                {
                    id: 'trigger_node',
                    name: 'Trigger',
                    type: 'trigger',
                    config: {
                        type: 'event',
                        filters: {
                            events: [
                                {
                                    id: '$account_custom_property_changed',
                                    name: 'Account custom property changed',
                                    type: 'events',
                                    order: 0,
                                    properties: [
                                        { key: 'property_name', value: 'Plan', operator: 'exact', type: 'event' },
                                        { key: 'current_value', value: 'enterprise', operator: 'exact', type: 'event' },
                                    ],
                                },
                            ],
                            properties: [],
                            // properties.current_value == 'enterprise' AND properties.property_name == 'Plan'
                            bytecode: [
                                '_H',
                                1,
                                32,
                                'enterprise',
                                32,
                                'current_value',
                                32,
                                'properties',
                                1,
                                2,
                                11,
                                32,
                                'Plan',
                                32,
                                'property_name',
                                32,
                                'properties',
                                1,
                                2,
                                11,
                                3,
                                2,
                            ],
                        },
                    },
                },
                { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
            ],
            edges: [{ from: 'trigger_node', to: 'exit_node', type: 'continue' }],
        }

        it.each([
            ['matching', 'enterprise', 'success', 'exit_node'],
            ['non-matching', 'free', 'skipped', null],
        ])(
            'reports a %s current_value filter result',
            async (_, currentValue, expectedStatus, expectedNextActionId) => {
                const res = await supertest(app)
                    .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
                    .send({
                        globals: {
                            ...globals,
                            event: {
                                ...globals.event!,
                                event: '$account_custom_property_changed',
                                properties: {
                                    ...globals.event!.properties,
                                    property_name: 'Plan',
                                    current_value: currentValue,
                                },
                            },
                        },
                        mock_async_functions: true,
                        configuration: { ...accountPropertyChangedFlowConfiguration, team_id: team.id },
                    })

                expect(res.status).toEqual(200)
                expect(res.body.status).toEqual(expectedStatus)
                expect(res.body.nextActionId).toEqual(expectedNextActionId)
                if (expectedStatus === 'skipped') {
                    expect(res.body.logs).toEqual(
                        expect.arrayContaining([
                            expect.objectContaining({ message: 'Workflow trigger did not match the event.' }),
                        ])
                    )
                }
            }
        )

        it('matches the filter against a clickhouse_event whose properties are an object', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
                .send({
                    clickhouse_event: {
                        uuid: new UUIDT().toString(),
                        event: '$account_custom_property_changed',
                        distinct_id: 'distinct-id',
                        timestamp: '2021-09-28 14:00:00.000',
                        properties: { property_name: 'Plan', current_value: 'enterprise' },
                    },
                    mock_async_functions: true,
                    configuration: { ...accountPropertyChangedFlowConfiguration, team_id: team.id },
                })

            expect(res.status).toEqual(200)
            expect(res.body).toMatchObject({ status: 'success', nextActionId: 'exit_node' })
        })

        const slackMessageFlowConfiguration = {
            id: 'slack-message-flow',
            team_id: 0,
            name: 'Slack message flow',
            actions: [
                {
                    id: 'trigger_node',
                    name: 'Trigger',
                    type: 'trigger',
                    config: {
                        type: 'internal-event',
                        filters: {
                            source: 'internal-events',
                            events: [{ id: '$slack_message_received', type: 'events' }],
                            properties: [{ key: 'channel', value: 'C0ALERTS', operator: 'exact', type: 'event' }],
                            // properties.channel == 'C0ALERTS'
                            bytecode: ['_H', 1, 32, 'C0ALERTS', 32, 'channel', 32, 'properties', 1, 2, 11],
                        },
                    },
                },
                { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
            ],
            edges: [{ from: 'trigger_node', to: 'exit_node', type: 'continue' }],
        }

        it.each([
            ['skips a non-slack event', '$pageview', 'skipped', null],
            ['passes a matching slack message', '$slack_message_received', 'success', 'exit_node'],
        ])(
            '%s against a Slack-connected internal-event trigger',
            async (_, eventName, expectedStatus, expectedNextActionId) => {
                const res = await supertest(app)
                    .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
                    .send({
                        globals: {
                            ...globals,
                            event: {
                                ...globals.event!,
                                event: eventName,
                                properties: { channel: 'C0ALERTS', text: 'deploy failed' },
                            },
                        },
                        mock_async_functions: true,
                        configuration: { ...slackMessageFlowConfiguration, team_id: team.id },
                    })

                expect(res.status).toEqual(200)
                expect(res.body.status).toEqual(expectedStatus)
                expect(res.body.nextActionId).toEqual(expectedNextActionId)
                if (expectedStatus === 'skipped') {
                    expect(res.body.logs).toEqual(
                        expect.arrayContaining([
                            expect.objectContaining({
                                message: expect.stringContaining('would not trigger this workflow'),
                            }),
                        ])
                    )
                }
            }
        )
    })

    describe('hogflow wait_until_condition test invocations', () => {
        // Matches events whose name equals `eventName` - same shape the serializer compiles
        // for an "events to wait for" entry.
        const eventBytecode = (eventName: string): any[] => ['_H', 1, 32, eventName, 32, 'event', 1, 1, 11]

        const waitFlowConfiguration = {
            name: 'Wait flow',
            actions: [
                { id: 'trigger_node', name: 'Trigger', type: 'trigger', config: { type: 'event', filters: {} } },
                {
                    id: 'wait_node',
                    name: 'Wait',
                    type: 'wait_until_condition',
                    config: {
                        events: [
                            {
                                filters: {
                                    bytecode: eventBytecode('follow_up'),
                                    events: [{ id: 'follow_up', name: 'follow_up', type: 'events', order: 0 }],
                                },
                            },
                        ],
                        condition: { filters: null },
                        max_wait_duration: '5m',
                    },
                },
                { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
            ],
            edges: [
                { from: 'wait_node', to: 'exit_node', type: 'branch', index: 0 },
                { from: 'wait_node', to: 'exit_node', type: 'continue' },
            ],
        }

        it.each([
            ['matching', 'follow_up', 'exit_node'],
            ['non-matching', 'some_other_event', 'wait_node'],
        ])('a %s test event resolves the wait step correctly', async (_, eventName, expectedNextActionId) => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
                .send({
                    globals: { ...globals, event: { ...globals.event!, event: eventName } },
                    mock_async_functions: true,
                    configuration: waitFlowConfiguration,
                    current_action_id: 'wait_node',
                })

            expect(res.status).toEqual(200)
            expect(res.body.status).toEqual('success')
            expect(res.body.nextActionId).toEqual(expectedNextActionId)
        })
    })

    it('redacts a flow function action secret from mocked async function logs and a crashed step', async () => {
        const SECRET_TOKEN = 'super-secret-flow-token-xyz'

        await insertHogFunctionTemplate(hub.postgres, {
            id: 'template-cdp-api-flow-secret-fetch',
            name: 'Flow secret fetch',
            code: `fetch(inputs.url, { 'method': 'POST', 'headers': { 'Authorization': f'Bearer {inputs.access_token}' } })`,
            inputs_schema: [
                { key: 'url', type: 'string', label: 'URL', secret: false, required: true },
                { key: 'access_token', type: 'string', label: 'Access token', secret: true, required: true },
            ],
        })

        const flowConfiguration = {
            name: 'Flow with secret fetch',
            actions: [
                { id: 'trigger_node', name: 'Trigger', type: 'trigger', config: { type: 'event', filters: {} } },
                {
                    id: 'fetch_node',
                    name: 'Fetch',
                    type: 'function',
                    config: {
                        template_id: 'template-cdp-api-flow-secret-fetch',
                        inputs: {
                            url: { value: 'https://example.com/hook' },
                            access_token: { value: SECRET_TOKEN },
                        },
                    },
                },
                { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
            ],
            edges: [
                { from: 'trigger_node', to: 'fetch_node', type: 'continue' },
                { from: 'fetch_node', to: 'exit_node', type: 'continue' },
            ],
        }

        const testRun = (): supertest.Test =>
            supertest(app).post(`/api/projects/${team.id}/hog_flows/new/invocations`).send({
                globals,
                mock_async_functions: true,
                configuration: flowConfiguration,
                current_action_id: 'fetch_node',
            })

        const res = await testRun()

        expect(res.status).toEqual(200)
        const allLogText = res.body.logs.map((log: any) => log.message).join('\n')
        expect(allLogText).not.toContain(SECRET_TOKEN)
        // Confirm redaction actually ran, rather than passing because no fetch log was emitted.
        expect(allLogText).toContain('***REDACTED***')

        jest.spyOn(api['hogFlowExecutor'], 'executeCurrentAction').mockRejectedValueOnce(
            new Error(`Request with Bearer ${SECRET_TOKEN} failed`)
        )
        const crashed = await testRun()

        expect(crashed.status).toEqual(500)
        expect(crashed.body.error).toEqual(['Request with Bearer ***REDACTED*** failed'])
    })

    it('gives a function step in a test of an unsaved workflow the workflow id new', async () => {
        await insertHogFunctionTemplate(hub.postgres, {
            id: 'template-cdp-api-flow-print-source',
            name: 'Flow print source',
            code: `print(f'workflow id: {source.id}, {inputs.note}')`,
            inputs_schema: [{ key: 'note', type: 'string', label: 'Note', secret: false, required: true }],
        })

        const res = await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
            .send({
                globals,
                mock_async_functions: true,
                current_action_id: 'print_node',
                configuration: {
                    name: 'Unsaved flow with a function step',
                    actions: [
                        {
                            id: 'trigger_node',
                            name: 'Trigger',
                            type: 'trigger',
                            config: { type: 'event', filters: {} },
                        },
                        {
                            id: 'print_node',
                            name: 'Print',
                            type: 'function',
                            config: {
                                template_id: 'template-cdp-api-flow-print-source',
                                inputs: { note: { value: 'printed' } },
                            },
                        },
                        { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                    ],
                    edges: [
                        { from: 'trigger_node', to: 'print_node', type: 'continue' },
                        { from: 'print_node', to: 'exit_node', type: 'continue' },
                    ],
                },
            })

        expect(res.body).toMatchObject({ status: 'success', errors: [] })
        expect(res.body.logs.map((log: any) => log.message)).toContain('[Action:print_node] workflow id: new, printed')
    })

    it('returns only the next step id from a branch step test run', async () => {
        const SECRET_TOKEN = 'fake-branch-next-step-value-xyz'
        const ALWAYS_TRUE_BYTECODE = ['_H', 1, 29]

        await insertHogFunctionTemplate(hub.postgres, {
            id: 'template-cdp-api-flow-branch-fetch',
            name: 'Flow branch fetch',
            code: `fetch(inputs.url, { 'method': 'POST', 'headers': { 'Authorization': f'Bearer {inputs.access_token}' } })`,
            inputs_schema: [
                { key: 'url', type: 'string', label: 'URL', secret: false, required: true },
                { key: 'access_token', type: 'string', label: 'Access token', secret: true, required: true },
            ],
        })

        const res = await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
            .send({
                globals,
                mock_async_functions: true,
                current_action_id: 'branch_node',
                configuration: {
                    name: 'Flow with a branch before a fetch',
                    actions: [
                        {
                            id: 'trigger_node',
                            name: 'Trigger',
                            type: 'trigger',
                            config: { type: 'event', filters: {} },
                        },
                        {
                            id: 'branch_node',
                            name: 'Branch',
                            type: 'conditional_branch',
                            config: { conditions: [{ filters: { bytecode: ALWAYS_TRUE_BYTECODE } }] },
                            output_variable: { key: 'next_step', result_path: 'conditionResult.nextAction.id' },
                        },
                        {
                            id: 'fetch_node',
                            name: 'Fetch',
                            type: 'function',
                            config: {
                                template_id: 'template-cdp-api-flow-branch-fetch',
                                inputs: {
                                    url: { value: 'https://example.com/hook' },
                                    access_token: { value: SECRET_TOKEN },
                                },
                            },
                        },
                        { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                    ],
                    edges: [
                        { from: 'trigger_node', to: 'branch_node', type: 'continue' },
                        { from: 'branch_node', to: 'fetch_node', type: 'branch', index: 0 },
                        { from: 'branch_node', to: 'exit_node', type: 'continue' },
                        { from: 'fetch_node', to: 'exit_node', type: 'continue' },
                    ],
                },
            })

        expect(res.status).toEqual(200)
        expect(res.body).toMatchObject({
            status: 'success',
            nextActionId: 'fetch_node',
            execResult: { conditionResult: { nextAction: { id: 'fetch_node' } } },
            variables: { next_step: 'fetch_node' },
        })
        expect(JSON.stringify(res.body)).not.toContain(SECRET_TOKEN)
    })

    it.each([
        ['real', false, ['https://example.com']],
        ['mocked', true, []],
    ])('reports the origins a flow step with %s requests sent to', async (_, mockAsyncFunctions, expectedOrigins) => {
        mockFetch.mockImplementation(() =>
            Promise.resolve({
                status: 200,
                headers: { 'Content-Type': 'application/json' },
                json: () => Promise.resolve({}),
                text: () => Promise.resolve('{}'),
                dump: () => Promise.resolve(),
            })
        )
        await insertHogFunctionTemplate(hub.postgres, {
            id: 'template-cdp-api-flow-origin-fetch',
            name: 'Flow origin fetch',
            code: `fetch(inputs.url, { 'method': 'POST' })`,
            inputs_schema: [{ key: 'url', type: 'string', label: 'URL', secret: false, required: true }],
        })

        const res = await supertest(app)
            .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
            .send({
                globals,
                mock_async_functions: mockAsyncFunctions,
                current_action_id: 'fetch_node',
                configuration: {
                    name: 'Flow with a fetch',
                    actions: [
                        {
                            id: 'trigger_node',
                            name: 'Trigger',
                            type: 'trigger',
                            config: { type: 'event', filters: {} },
                        },
                        {
                            id: 'fetch_node',
                            name: 'Fetch',
                            type: 'function',
                            config: {
                                template_id: 'template-cdp-api-flow-origin-fetch',
                                inputs: { url: { value: 'https://user:password@example.com/hook?token=abc' } },
                            },
                        },
                        { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                    ],
                    edges: [
                        { from: 'trigger_node', to: 'fetch_node', type: 'continue' },
                        { from: 'fetch_node', to: 'exit_node', type: 'continue' },
                    ],
                },
            })

        expect(res.status).toEqual(200)
        expect(res.body).toMatchObject({ errors: [], request_origins: expectedOrigins })
    })

    describe('message team member on Slack in the step test panel', () => {
        const runStepTest = async (recipient: string): Promise<supertest.Response> => {
            await insertHogFunctionTemplate(hub.postgres, {
                id: slackDmTeamMemberTemplate.id,
                name: slackDmTeamMemberTemplate.name,
                code: slackDmTeamMemberTemplate.code,
                inputs_schema: slackDmTeamMemberTemplate.inputs_schema,
            })
            const slack = await insertIntegration(hub.postgres, team.id, {
                kind: 'slack',
                config: {},
                sensitive_config: { access_token: 'xoxb-test' },
            })

            return await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/new/invocations`)
                .send({
                    globals,
                    mock_async_functions: true,
                    current_action_id: 'dm_node',
                    configuration: {
                        name: 'Flow that messages a team member',
                        actions: [
                            {
                                id: 'trigger_node',
                                name: 'Trigger',
                                type: 'trigger',
                                config: { type: 'event', filters: {} },
                            },
                            {
                                id: 'dm_node',
                                name: 'Message team member',
                                type: 'function',
                                config: {
                                    template_id: slackDmTeamMemberTemplate.id,
                                    inputs: {
                                        slack_workspace: { value: slack.id },
                                        recipient: { value: recipient },
                                        text: { value: 'Ticket needs you' },
                                    },
                                },
                            },
                            { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                        ],
                        edges: [
                            { from: 'trigger_node', to: 'dm_node', type: 'continue' },
                            { from: 'dm_node', to: 'exit_node', type: 'continue' },
                        ],
                    },
                })
        }

        it('reports a mocked send and says nobody got a message', async () => {
            const res = await runStepTest('ada@example.com')

            expect(res.status).toEqual(200)
            expect(JSON.stringify(res.body.logs)).toContain(
                'Message team member on Slack was mocked. Nobody was sent a message.'
            )
            expect(res.body.execResult).toEqual({
                outcome: 'sent',
                detail: 'Mocked: no message was sent.',
                slack_user_id: 'U0MOCK',
            })
        })

        it('reports the skip result Django gives for an empty recipient', async () => {
            const res = await runStepTest('  ')

            expect(res.status).toEqual(200)
            expect(JSON.stringify(res.body.logs)).toContain('The recipient is empty, so no Slack message was sent.')
            expect(res.body.execResult).toEqual({
                outcome: 'skipped',
                detail: 'The recipient is empty, so no Slack message was sent.',
                slack_user_id: null,
            })
        })
    })

    describe('with the test sender worker configured', () => {
        const world = useSandboxWorld()
        const workerSecret = 'cdp-api-sandbox-test-secret'
        const workerJwt = new ScopedServiceJwt(PosthogJwtAudience.WORKFLOWS_SANDBOX_EMAIL_TEST, workerSecret)
        const { internalFetch } = jest.requireActual<typeof import('~/common/utils/request')>('~/common/utils/request')
        let defaultInternalFetch: ReturnType<typeof mockInternalFetch.getMockImplementation>
        let events: SandboxEmailEvents
        let sandboxApi: CdpApi
        let sandboxApp: express.Application
        let sandboxServer: Server
        let workerServer: Server

        beforeAll(() => {
            events = sandboxEventsCapturedInMemory(world.postgres)
            defaultInternalFetch = mockInternalFetch.getMockImplementation()
        })

        beforeEach(async () => {
            const workerApp = setupExpressApp()
            workerApp.use(sandboxEmailTestRouter({ jwt: workerJwt, service: world.service(), events, sesBucket: null }))
            const workerPort = await new Promise<number>((resolve) => {
                workerServer = workerApp.listen(0, (...listened: unknown[]) => resolve(Number(listened[0])))
            })
            sandboxApi = new CdpApi(
                {
                    ...hub,
                    WORKFLOWS_SANDBOX_SENDER_ENABLED: true,
                    WORKFLOWS_SANDBOX_EMAIL_TEST_URL: `http://127.0.0.1:${workerPort}`,
                    WORKFLOWS_SANDBOX_EMAIL_TEST_JWT_SECRET: workerSecret,
                },
                cdpDeps,
                { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() }
            )
            sandboxApp = setupExpressApp()
            sandboxApp.use('/', sandboxApi.router())
            sandboxServer = sandboxApp.listen(0, () => {})
            mockInternalFetch.mockImplementation(internalFetch)
        })

        afterEach(async () => {
            mockInternalFetch.mockImplementation(defaultInternalFetch!)
            sandboxServer.close()
            workerServer.close()
            await sandboxApi.stop()
        })

        it('delivers a test of an unsaved workflow through the test sender as workflow new', async () => {
            const member = `member-${world.team.id}@example.com`
            await world.addMember(member)

            const res = await supertest(sandboxApp)
                .post(`/api/projects/${world.team.id}/hog_flows/new/invocations`)
                .send({
                    globals,
                    mock_async_functions: false,
                    current_action_id: 'email_node',
                    configuration: {
                        name: 'Unsaved flow with a test sender email',
                        actions: [
                            {
                                id: 'trigger_node',
                                name: 'Trigger',
                                type: 'trigger',
                                config: { type: 'event', filters: {} },
                            },
                            {
                                id: 'email_node',
                                name: 'Email',
                                type: 'email_sandbox',
                                config: {
                                    inputs: {
                                        email: {
                                            templating: 'liquid',
                                            value: { to: { email: member }, subject: 'Hi', text: 'Hello' },
                                        },
                                    },
                                },
                            },
                            { id: 'exit_node', name: 'Exit', type: 'exit', config: {} },
                        ],
                        edges: [
                            { from: 'trigger_node', to: 'email_node', type: 'continue' },
                            { from: 'email_node', to: 'exit_node', type: 'continue' },
                        ],
                    },
                })

            expect(res.body).toMatchObject({ status: 'success', errors: [] })
            expect(world.ses.delivered.map((email) => email.tags.ph_sbx_flow)).toEqual(['new'])
        })
    })

    describe('batch hogflow invocations', () => {
        let batchHogFlow: HogFlow

        beforeEach(async () => {
            batchHogFlow = await insertHogFlow({
                id: new UUIDT().toString(),
                name: 'test batch hog flow',
                status: 'active',
                version: 1,
                exit_condition: 'exit_on_conversion',
                edges: [],
                actions: [],
                trigger: {
                    type: 'batch',
                    filters: {
                        properties: [
                            {
                                key: 'email',
                                value: 'test@posthog.com',
                                operator: 'exact',
                                type: 'person',
                            },
                        ],
                    },
                },
            })
        })

        it('errors if missing team', async () => {
            const nonExistentTeamId = new UUIDT().toString()
            const res = await supertest(app)
                .post(`/api/projects/${nonExistentTeamId}/hog_flows/${batchHogFlow.id}/batch_invocations/job-123`)
                .send({})

            expect(res.status).toEqual(404)
            expect(res.body.error).toEqual('Team not found')
        })

        it('errors if missing hog flow', async () => {
            const nonExistentUuid = new UUIDT().toString()
            const res = await supertest(app)
                .post(`/api/projects/${batchHogFlow.team_id}/hog_flows/${nonExistentUuid}/batch_invocations/job-123`)
                .send({})

            expect(res.status).toEqual(404)
            expect(res.body.error).toEqual('Workflow not found')
        })

        it('errors if hog flow is not a batch trigger type', async () => {
            const nonBatchHogFlow = await insertHogFlow({
                id: new UUIDT().toString(),
                name: 'test non-batch hog flow',
                status: 'active',
                version: 1,
                exit_condition: 'exit_on_conversion',
                edges: [],
                actions: [],
                trigger: {
                    type: 'event',
                    filters: {},
                },
            })

            const res = await supertest(app)
                .post(
                    `/api/projects/${nonBatchHogFlow.team_id}/hog_flows/${nonBatchHogFlow.id}/batch_invocations/job-123`
                )
                .send({})

            expect(res.status).toEqual(400)
            expect(res.body.error).toEqual('Only batch Workflows are supported for batch jobs')
        })

        it('queues batch job to the cyclotron resolver', async () => {
            const createJobMock = jest.fn().mockResolvedValue('resolver-job-id')
            api['batchResolverProducer'] = fakeJobProducer({
                createJob: createJobMock,
                countInFlightJobs: jest.fn().mockResolvedValue({ count: 0, byAction: {}, positionUnknown: 0 }),
            })

            try {
                const res = await supertest(app)
                    .post(
                        `/api/projects/${batchHogFlow.team_id}/hog_flows/${batchHogFlow.id}/batch_invocations/job-789`
                    )
                    .send({
                        filters: { filter_test_accounts: true },
                        max_audience_size: 1234,
                        variables: { foo: 'bar' },
                    })

                expect(res.status).toEqual(200)
                expect(res.body).toEqual({ status: 'queued' })

                expect(createJobMock).toHaveBeenCalledTimes(1)
                const arg = createJobMock.mock.calls[0][0]
                expect(arg).toMatchObject({
                    teamId: batchHogFlow.team_id,
                    queueName: 'hogflow_batch_resolve',
                    parentRunId: 'job-789',
                    functionId: batchHogFlow.id,
                })
                expect(arg.state).toBeInstanceOf(Buffer)
                const state = parseJSON((arg.state as Buffer).toString('utf-8')) as Record<string, unknown>
                expect(state).toMatchObject({
                    batchJobId: 'job-789',
                    teamId: batchHogFlow.team_id,
                    hogFlowId: batchHogFlow.id,
                    filters: {
                        properties: (batchHogFlow as any).trigger.filters.properties,
                        filter_test_accounts: true,
                    },
                    maxAudienceSize: 1234,
                    variables: { foo: 'bar' },
                    cursor: null,
                    totalEnqueued: 0,
                    pagesProcessed: 0,
                })
                // No email action in the flow, so the audience must not be deduped by email
                expect(state.dedupeKey).toBeUndefined()
            } finally {
                api['batchResolverProducer'] = null
            }
        })

        it.each([
            ['a deadline', { wait_until: '2026-10-17T10:00:00Z' }, 200, '2026-10-17T10:00:00.000Z'],
            ['no request', undefined, 200, undefined],
            ['an unreadable deadline', { wait_until: 'soon' }, 400, undefined],
        ])(
            'resolves the audience up front only on a valid deadline: %s',
            async (_desc, audienceSnapshot, status, waitUntil) => {
                const createJobMock = jest.fn().mockResolvedValue('resolver-job-id')
                api['batchResolverProducer'] = fakeJobProducer({ createJob: createJobMock })

                try {
                    const res = await supertest(app)
                        .post(
                            `/api/projects/${batchHogFlow.team_id}/hog_flows/${batchHogFlow.id}/batch_invocations/job-794`
                        )
                        .send({ audience_snapshot: audienceSnapshot })

                    expect(res.status).toEqual(status)
                    if (status !== 200) {
                        expect(createJobMock).not.toHaveBeenCalled()
                        return
                    }
                    const arg = createJobMock.mock.calls[0][0]
                    // The resolver asks Django for the snapshot on its first dequeue, so the job starts now.
                    expect(arg.scheduled).toBeUndefined()
                    const state = parseJSON((arg.state as Buffer).toString('utf-8')) as Record<string, any>
                    expect(state.audienceSnapshot).toEqual(waitUntil ? { waitUntil } : undefined)
                } finally {
                    api['batchResolverProducer'] = null
                }
            }
        )

        it.each([
            ['a deadline', { id: 7, team_id: 1, wait_until: '2026-10-17T10:00:00Z' }, 200, '2026-10-17T10:00:00.000Z'],
            ['no deadline', { id: 7, team_id: 1 }, 200, undefined],
            ['an unreadable deadline', { id: 7, team_id: 1, wait_until: 'tomorrow-ish' }, 400, undefined],
            ['a non-string deadline', { id: 7, team_id: 1, wait_until: 1234 }, 400, undefined],
        ])(
            'parks a realtime cohort resolver only on a valid deadline: %s',
            async (_desc, cohort, status, parkedUntil) => {
                const createJobMock = jest.fn().mockResolvedValue('resolver-job-id')
                api['batchResolverProducer'] = fakeJobProducer({ createJob: createJobMock })

                try {
                    const res = await supertest(app)
                        .post(
                            `/api/projects/${batchHogFlow.team_id}/hog_flows/${batchHogFlow.id}/batch_invocations/job-793`
                        )
                        .send({ realtime_cohort: cohort })

                    expect(res.status).toEqual(status)
                    if (status !== 200) {
                        expect(createJobMock).not.toHaveBeenCalled()
                        return
                    }
                    const arg = createJobMock.mock.calls[0][0]
                    expect(arg.scheduled?.toISOString()).toEqual(parkedUntil)
                    const state = parseJSON((arg.state as Buffer).toString('utf-8')) as Record<string, any>
                    expect(state.realtimeCohort).toEqual({
                        id: 7,
                        teamId: 1,
                        ...(parkedUntil ? { waitUntil: parkedUntil } : {}),
                    })
                } finally {
                    api['batchResolverProducer'] = null
                }
            }
        )

        it('resolves the audience from the posted snapshot, not the live trigger filters', async () => {
            // The snapshot was validated at confirm time - re-reading the trigger here would let an
            // edit racing the dispatch widen the send past what was previewed.
            const snapshotProperties = [{ key: 'email', type: 'person', value: 'a', operator: 'icontains' }]

            const createJobMock = jest.fn().mockResolvedValue('resolver-job-id')
            api['batchResolverProducer'] = fakeJobProducer({
                createJob: createJobMock,
                countInFlightJobs: jest.fn().mockResolvedValue({ count: 0, byAction: {}, positionUnknown: 0 }),
            })

            try {
                const res = await supertest(app)
                    .post(
                        `/api/projects/${batchHogFlow.team_id}/hog_flows/${batchHogFlow.id}/batch_invocations/job-791`
                    )
                    .send({ filters: { properties: snapshotProperties, assignment_status: 'assigned' } })

                expect(res.status).toEqual(200)
                const arg = createJobMock.mock.calls[0][0]
                const state = parseJSON((arg.state as Buffer).toString('utf-8')) as Record<string, any>
                expect(state.filters.properties).toEqual(snapshotProperties)
                expect(state.filters.assignment_status).toEqual('assigned')
                expect(state.filters.all_roles_unassigned).toBeUndefined()
                expect(state.filters.properties).not.toEqual((batchHogFlow as any).trigger.filters.properties)
            } finally {
                api['batchResolverProducer'] = null
            }
        })

        it('takes the whole assignment filter from the snapshot instead of one key at a time', async () => {
            // A snapshot saved before assignment statuses existed carries assignee ids and no status.
            // If the status came off the live trigger instead, Django would reject 'unassigned'
            // paired with those ids and the run would fail.
            const statusFlow = await insertHogFlow({
                id: new UUIDT().toString(),
                name: 'test batch hog flow with an assignment status',
                status: 'active',
                version: 1,
                exit_condition: 'exit_on_conversion',
                edges: [],
                actions: [],
                trigger: {
                    type: 'batch',
                    filters: {
                        audience_type: 'accounts',
                        properties: [],
                        assignment_status: 'unassigned',
                        assigned_to_user_ids: [],
                    },
                },
            })

            const createJobMock = jest.fn().mockResolvedValue('resolver-job-id')
            api['batchResolverProducer'] = fakeJobProducer({
                createJob: createJobMock,
                countInFlightJobs: jest.fn().mockResolvedValue({ count: 0, byAction: {}, positionUnknown: 0 }),
            })

            try {
                const res = await supertest(app)
                    .post(`/api/projects/${statusFlow.team_id}/hog_flows/${statusFlow.id}/batch_invocations/job-792`)
                    .send({ filters: { audience_type: 'accounts', properties: [], assigned_to_user_ids: [7] } })

                expect(res.status).toEqual(200)
                const arg = createJobMock.mock.calls[0][0]
                const state = parseJSON((arg.state as Buffer).toString('utf-8')) as Record<string, any>
                expect(state.filters.assigned_to_user_ids).toEqual([7])
                expect(state.filters.assignment_status).toBeUndefined()
            } finally {
                api['batchResolverProducer'] = null
            }
        })

        it('sets email dedupe on the resolver state when the flow sends email to the default {{person.properties.email}}', async () => {
            const emailHogFlow = await insertHogFlow({
                id: new UUIDT().toString(),
                name: 'test batch email hog flow',
                status: 'active',
                version: 1,
                exit_condition: 'exit_on_conversion',
                edges: [],
                actions: [
                    {
                        id: 'email_1',
                        type: 'function_email',
                        name: 'Send email',
                        config: {
                            template_id: 'template-email',
                            inputs: {
                                email: {
                                    value: {
                                        to: { email: '{{ person.properties.email }}', name: '' },
                                        from: {},
                                        subject: 'Hi',
                                        text: 'Hello',
                                        html: '<p>Hello</p>',
                                    },
                                },
                            },
                        },
                    },
                ] as any,
                trigger: {
                    type: 'batch',
                    filters: { properties: [] },
                },
            })

            const createJobMock = jest.fn().mockResolvedValue('resolver-job-id')
            api['batchResolverProducer'] = fakeJobProducer({
                createJob: createJobMock,
                countInFlightJobs: jest.fn().mockResolvedValue({ count: 0, byAction: {}, positionUnknown: 0 }),
            })

            try {
                const res = await supertest(app)
                    .post(
                        `/api/projects/${emailHogFlow.team_id}/hog_flows/${emailHogFlow.id}/batch_invocations/job-790`
                    )
                    .send({})

                expect(res.status).toEqual(200)
                const arg = createJobMock.mock.calls[0][0]
                const state = parseJSON((arg.state as Buffer).toString('utf-8')) as Record<string, unknown>
                expect(state.dedupeKey).toEqual('email')
            } finally {
                api['batchResolverProducer'] = null
            }
        })

        it('skips email dedupe when the flow sends to a customized recipient (e.g. work_email)', async () => {
            // Regression guard for the wrong-property footgun: if the customer wired their
            // email action to send to `person.properties.work_email`, deduping on
            // `person.properties.email` would collapse the wrong groups. Better to skip dedupe.
            const emailHogFlow = await insertHogFlow({
                id: new UUIDT().toString(),
                name: 'test batch email hog flow (custom recipient)',
                status: 'active',
                version: 1,
                exit_condition: 'exit_on_conversion',
                edges: [],
                actions: [
                    {
                        id: 'email_1',
                        type: 'function_email',
                        name: 'Send email',
                        config: {
                            template_id: 'template-email',
                            inputs: {
                                email: {
                                    value: {
                                        to: { email: '{{ person.properties.work_email }}', name: '' },
                                        from: {},
                                        subject: 'Hi',
                                        text: 'Hello',
                                        html: '<p>Hello</p>',
                                    },
                                },
                            },
                        },
                    },
                ] as any,
                trigger: {
                    type: 'batch',
                    filters: { properties: [] },
                },
            })

            const createJobMock = jest.fn().mockResolvedValue('resolver-job-id')
            api['batchResolverProducer'] = fakeJobProducer({
                createJob: createJobMock,
                countInFlightJobs: jest.fn().mockResolvedValue({ count: 0, byAction: {}, positionUnknown: 0 }),
            })

            try {
                const res = await supertest(app)
                    .post(
                        `/api/projects/${emailHogFlow.team_id}/hog_flows/${emailHogFlow.id}/batch_invocations/job-791`
                    )
                    .send({})

                expect(res.status).toEqual(200)
                const arg = createJobMock.mock.calls[0][0]
                const state = parseJSON((arg.state as Buffer).toString('utf-8')) as Record<string, unknown>
                expect(state.dedupeKey).toBeUndefined()
            } finally {
                api['batchResolverProducer'] = null
            }
        })
    })

    describe('scheduled hogflow invocations', () => {
        let scheduleHogFlow: HogFlow
        let mockQueueInvocations: jest.Mock

        beforeEach(async () => {
            mockQueueInvocations = jest.fn().mockResolvedValue(undefined)
            api['hogflowQueue'] = { queueInvocations: mockQueueInvocations } as any

            scheduleHogFlow = await insertHogFlow({
                id: new UUIDT().toString(),
                name: 'test schedule hog flow',
                status: 'active',
                version: 1,
                exit_condition: 'exit_only_at_end',
                edges: [],
                actions: [],
                trigger: {
                    type: 'schedule',
                },
            })
        })

        it('errors if missing team', async () => {
            const nonExistentTeamId = new UUIDT().toString()
            const res = await supertest(app)
                .post(`/api/projects/${nonExistentTeamId}/hog_flows/${scheduleHogFlow.id}/scheduled_invocations`)
                .send({})

            expect(res.status).toEqual(404)
            expect(res.body.error).toEqual('Team not found')
        })

        it('errors if missing hog flow', async () => {
            const nonExistentUuid = new UUIDT().toString()
            const res = await supertest(app)
                .post(`/api/projects/${scheduleHogFlow.team_id}/hog_flows/${nonExistentUuid}/scheduled_invocations`)
                .send({})

            expect(res.status).toEqual(404)
            expect(res.body.error).toEqual('Workflow not found')
        })

        it('errors if trigger type is not schedule', async () => {
            const eventHogFlow = await insertHogFlow({
                id: new UUIDT().toString(),
                name: 'test event hog flow',
                status: 'active',
                version: 1,
                exit_condition: 'exit_on_conversion',
                edges: [],
                actions: [],
                trigger: {
                    type: 'event',
                    filters: {},
                },
            })

            const res = await supertest(app)
                .post(`/api/projects/${eventHogFlow.team_id}/hog_flows/${eventHogFlow.id}/scheduled_invocations`)
                .send({})

            expect(res.status).toEqual(400)
            expect(res.body.error).toEqual('Workflow trigger must be of type "schedule"')
        })

        it('queues invocation and returns queued status', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${scheduleHogFlow.team_id}/hog_flows/${scheduleHogFlow.id}/scheduled_invocations`)
                .send({ variables: { greeting: 'Hello' } })

            expect(res.status).toEqual(200)
            expect(res.body.status).toEqual('queued')
            expect(res.body.invocation_id).toBeDefined()
            expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
        })

        it.each([
            ['once when the run is queued', false, 200],
            ['not at all when the run cannot be queued', true, 500],
        ])('counts the run as triggered %s', async (_desc, queueFails, expectedStatus) => {
            const producedToKafka = observeKafka()
            if (queueFails) {
                mockQueueInvocations.mockRejectedValueOnce(new Error('queue unavailable'))
            }

            const res = await supertest(app)
                .post(`/api/projects/${scheduleHogFlow.team_id}/hog_flows/${scheduleHogFlow.id}/scheduled_invocations`)
                .send({})

            expect(res.status).toEqual(expectedStatus)
            if (queueFails) {
                // A failed request flushes nothing, so flush here to expose a metric left in the buffer.
                await api['invocationResultsService'].monitoringService.flush()
            }
            const versioned = versionedAppSourceId(scheduleHogFlow.id, scheduleHogFlow.version)
            await waitForExpect(() =>
                expect(
                    producedToKafka()
                        .filter((row) => row.metric_name === 'triggered')
                        .map((row) => [row.app_source, row.app_source_id, row.count])
                        .sort()
                ).toEqual(
                    queueFails
                        ? []
                        : [
                              ['hog_flow', scheduleHogFlow.id, 1],
                              [HOG_FLOW_VERSION_APP_SOURCE, versioned, 1],
                          ].sort()
                )
            )
        })

        it('answers queued while the triggered metric is still being produced', async () => {
            const outputs = api['invocationResultsService'].monitoringService['outputs']
            const queueMessages = outputs.queueMessages.bind(outputs)
            let releaseMetrics!: () => void
            const metricsStalled = new Promise<void>((resolve) => (releaseMetrics = resolve))
            const queueSpy = jest
                .spyOn(outputs, 'queueMessages')
                .mockImplementation(async (name, messages) =>
                    name === APP_METRICS_OUTPUT ? metricsStalled : queueMessages(name, messages)
                )

            try {
                const res = await supertest(app)
                    .post(
                        `/api/projects/${scheduleHogFlow.team_id}/hog_flows/${scheduleHogFlow.id}/scheduled_invocations`
                    )
                    .send({})

                expect(res.status).toEqual(200)
                expect(res.body.status).toEqual('queued')
            } finally {
                releaseMetrics()
                queueSpy.mockRestore()
            }
        })

        it('stamps the run start into the state before the invocation is queued', async () => {
            // Snapshot at call time, so a stamp applied after queueInvocations does not count.
            let stateWhenQueued: string | undefined
            mockQueueInvocations.mockImplementation((invocations: any[]) => {
                stateWhenQueued = JSON.stringify(invocations[0].state)
                return Promise.resolve()
            })
            // `hub` is shared across this file, so the flag is restored rather than left on.
            const resultsEnabled = hub.HOG_INVOCATION_RESULTS_ENABLED
            hub.HOG_INVOCATION_RESULTS_ENABLED = true

            try {
                const res = await supertest(app)
                    .post(
                        `/api/projects/${scheduleHogFlow.team_id}/hog_flows/${scheduleHogFlow.id}/scheduled_invocations`
                    )
                    .send({})

                expect(res.status).toEqual(200)
                expect(parseJSON(stateWhenQueued!).firstScheduledAt).toEqual(expect.any(String))
            } finally {
                hub.HOG_INVOCATION_RESULTS_ENABLED = resultsEnabled
            }
        })

        it('drops the buffered lifecycle row when the invocation cannot be queued', async () => {
            const resultsEnabled = hub.HOG_INVOCATION_RESULTS_ENABLED
            hub.HOG_INVOCATION_RESULTS_ENABLED = true
            const rowsService = api['invocationResultsService'].invocationResultsRowsService
            const produceSpy = jest.spyOn(rowsService['outputs'], 'produce').mockResolvedValue(undefined as any)
            mockQueueInvocations.mockRejectedValueOnce(new Error('queue unavailable'))

            try {
                const res = await supertest(app)
                    .post(
                        `/api/projects/${scheduleHogFlow.team_id}/hog_flows/${scheduleHogFlow.id}/scheduled_invocations`
                    )
                    .send({})

                expect(res.status).toEqual(500)

                // The row outlives the request on the shared service, so a later flush would
                // publish a run that never entered cyclotron.
                await rowsService.flush()
                expect(produceSpy).not.toHaveBeenCalled()
            } finally {
                hub.HOG_INVOCATION_RESULTS_ENABLED = resultsEnabled
                produceSpy.mockRestore()
            }
        })

        it('refuses to queue a run over the workflow quota without waiting on metrics Kafka', async () => {
            const billableHogFlow = await insertHogFlow({
                ...scheduleHogFlow,
                id: new UUIDT().toString(),
                billable_action_types: ['function'],
            })
            const hogflowQueue = createInMemoryJobQueue()
            api['hogflowQueue'] = hogflowQueue
            await setTeamQuotaLimited(hub, team, 'workflow_destinations_dispatched', true)
            mockProducerObserver.resetKafkaProducer()
            const kafka = mockProducer['producer'] as unknown as { produce: jest.Mock }
            const stalledMetricAcks: (() => void)[] = []
            kafka.produce.mockImplementation((topic: string, ...rest: any[]) => {
                const ack = rest[rest.length - 1]
                if (topic === 'clickhouse_app_metrics2_test') {
                    stalledMetricAcks.push(() => ack?.())
                } else {
                    ack?.()
                }
            })

            try {
                const res = await supertest(app)
                    .post(
                        `/api/projects/${billableHogFlow.team_id}/hog_flows/${billableHogFlow.id}/scheduled_invocations`
                    )
                    .timeout(3000)
                    .send({})

                expect(res.status).toEqual(429)
                expect(res.body).toEqual({ error: 'The project is over its workflow quota' })
                expect(hogflowQueue.queued).toEqual([])
                await waitForExpect(() => {
                    const metrics = mockProducerObserver
                        .getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                        .map((message) => message.value)
                    expect(metrics).toContainEqual(
                        expect.objectContaining({
                            app_source_id: billableHogFlow.id,
                            metric_kind: 'failure',
                            metric_name: 'quota_limited',
                            count: 1,
                        })
                    )
                })
            } finally {
                kafka.produce.mockImplementation((...args: any[]) => args[args.length - 1]?.())
                stalledMetricAcks.forEach((ack) => ack())
                await setTeamQuotaLimited(hub, team, 'workflow_destinations_dispatched', false)
            }
        })

        it('queues invocation with empty variables when none provided', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${scheduleHogFlow.team_id}/hog_flows/${scheduleHogFlow.id}/scheduled_invocations`)
                .send({})

            expect(res.status).toEqual(200)
            expect(res.body.status).toEqual('queued')
            expect(res.body.invocation_id).toBeDefined()
            expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
        })

        const mintScheduledRunsToken = (
            teamIds: number[],
            { secret = 'local-dev-workflows-cancel-jwt', audience = 'posthog:workflows:scheduled_runs' } = {}
        ) => jwt.sign({ team_ids: teamIds }, secret, { audience, expiresIn: '2m' })

        it('queues every admissible run of a batch and answers each run in request order', async () => {
            const eventHogFlow = await insertHogFlow({
                ...scheduleHogFlow,
                id: new UUIDT().toString(),
                trigger: { type: 'event', filters: {} },
            })
            const hogflowQueue = createInMemoryJobQueue()
            api['hogflowQueue'] = hogflowQueue

            const res = await supertest(app)
                .post('/api/hog_flows/scheduled_invocations')
                .set({ Authorization: `Bearer ${mintScheduledRunsToken([team.id])}` })
                .send({
                    runs: [
                        { team_id: team.id, hog_flow_id: scheduleHogFlow.id, variables: { greeting: 'Hello' } },
                        { team_id: team.id, hog_flow_id: new UUIDT().toString() },
                        { team_id: team.id, hog_flow_id: eventHogFlow.id },
                        { team_id: team.id, hog_flow_id: scheduleHogFlow.id, variables: { greeting: 'Hi' } },
                    ],
                })

            expect(res.status).toEqual(200)
            expect(res.body.results).toEqual([
                { status: 'queued', invocation_id: hogflowQueue.queued[0].id },
                { status: 'workflow_not_found' },
                { status: 'not_a_schedule_trigger' },
                { status: 'queued', invocation_id: hogflowQueue.queued[1].id },
            ])
            expect(
                hogflowQueue.queued.map((invocation: any) => [invocation.functionId, invocation.state.variables])
            ).toEqual([
                [scheduleHogFlow.id, { greeting: 'Hello' }],
                [scheduleHogFlow.id, { greeting: 'Hi' }],
            ])
        })

        it.each([
            ['no token', () => ({}), () => ({ runs: [{ team_id: team.id, hog_flow_id: scheduleHogFlow.id }] })],
            ['no token and a malformed body', () => ({}), () => ({ runs: 'all of them' })],
            [
                'a token signed with the wrong key',
                () => ({ Authorization: `Bearer ${mintScheduledRunsToken([team.id], { secret: 'wrong-key' })}` }),
                () => ({ runs: [{ team_id: team.id, hog_flow_id: scheduleHogFlow.id }] }),
            ],
            [
                "another route's token",
                () => ({
                    Authorization: `Bearer ${mintScheduledRunsToken([team.id], { audience: 'posthog:workflows:manual_run' })}`,
                }),
                () => ({ runs: [{ team_id: team.id, hog_flow_id: scheduleHogFlow.id }] }),
            ],
            [
                'a token that leaves out a team of the batch',
                () => ({ Authorization: `Bearer ${mintScheduledRunsToken([team.id + 1])}` }),
                () => ({ runs: [{ team_id: team.id, hog_flow_id: scheduleHogFlow.id }] }),
            ],
        ])('refuses a batch with %s and queues nothing', async (_desc, headers, body) => {
            const hogflowQueue = createInMemoryJobQueue()
            api['hogflowQueue'] = hogflowQueue

            const res = await supertest(app).post('/api/hog_flows/scheduled_invocations').set(headers()).send(body())

            expect(res.status).toEqual(401)
            expect(hogflowQueue.queued).toEqual([])
        })

        it.each([100, 20])(
            'queues a batch of 100 runs and refuses 101 whatever the queue insert size (%i)',
            async (insertBatchSize) => {
                const hogflowQueue = createInMemoryJobQueue()
                api['hogflowQueue'] = hogflowQueue
                const defaultInsertBatchSize = hub.CDP_CYCLOTRON_INSERT_MAX_BATCH_SIZE
                hub.CDP_CYCLOTRON_INSERT_MAX_BATCH_SIZE = insertBatchSize
                const post = (length: number) =>
                    supertest(app)
                        .post('/api/hog_flows/scheduled_invocations')
                        .set({ Authorization: `Bearer ${mintScheduledRunsToken([team.id])}` })
                        .send({
                            runs: Array.from({ length }, () => ({ team_id: team.id, hog_flow_id: scheduleHogFlow.id })),
                        })
                try {
                    const refused = await post(101)
                    expect(refused.status).toEqual(400)
                    expect(hogflowQueue.queued).toEqual([])

                    const accepted = await post(100)
                    expect(accepted.status).toEqual(200)
                    expect(hogflowQueue.queued).toHaveLength(100)
                } finally {
                    hub.CDP_CYCLOTRON_INSERT_MAX_BATCH_SIZE = defaultInsertBatchSize
                }
            }
        )

        it('queues a batch of 100 runs in one insert when the queue inserts 20 rows at a time', async () => {
            const queue = new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, {
                ...hub,
                CDP_CYCLOTRON_INSERT_MAX_BATCH_SIZE: 20,
            })
            const cyclotron = new Pool({ connectionString: hub.CYCLOTRON_NODE_DATABASE_URL })
            await queue.startAsProducer()
            api['hogflowQueue'] = queue
            const pool = queue['manager']!['pool']
            const query = pool.query.bind(pool) as (...args: unknown[]) => Promise<unknown>
            let inserts = 0
            const failAfterFirstInsert = jest
                .spyOn(pool, 'query')
                .mockImplementation(((...args: unknown[]) =>
                    String(args[0]).includes('INSERT INTO cyclotron_jobs') && inserts++ > 0
                        ? Promise.reject(new Error('db down'))
                        : query(...args)) as typeof pool.query)
            try {
                const res = await supertest(app)
                    .post('/api/hog_flows/scheduled_invocations')
                    .set({ Authorization: `Bearer ${mintScheduledRunsToken([team.id])}` })
                    .send({
                        runs: Array.from({ length: 100 }, () => ({
                            team_id: team.id,
                            hog_flow_id: scheduleHogFlow.id,
                        })),
                    })
                const { rows } = await cyclotron.query(
                    'SELECT count(*)::int AS queued FROM cyclotron_jobs WHERE function_id = $1',
                    [scheduleHogFlow.id]
                )

                expect(res.status).toEqual(200)
                expect(rows[0].queued).toEqual(100)
            } finally {
                failAfterFirstInsert.mockRestore()
                await queue.stopProducer()
                await cyclotron.end()
            }
        })

        it.each([
            [
                503,
                'a workflow lookup before the insert',
                () => {
                    const query = hub.postgres.query.bind(hub.postgres)
                    return jest
                        .spyOn(hub.postgres, 'query')
                        .mockImplementation(((...args: Parameters<typeof query>) =>
                            args[3] === 'fetchHogFlows'
                                ? Promise.reject(new Error('db down'))
                                : query(...args)) as typeof query)
                },
            ],
            [
                500,
                'the queue insert',
                () => jest.spyOn(api['hogflowQueue'], 'queueInvocations').mockRejectedValueOnce(new Error('db down')),
            ],
        ])('answers a batch with %i and queues nothing when %s fails', async (status, _desc, breakStep) => {
            const hogflowQueue = createInMemoryJobQueue()
            api['hogflowQueue'] = hogflowQueue
            const broken = breakStep()

            const res = await supertest(app)
                .post('/api/hog_flows/scheduled_invocations')
                .set({ Authorization: `Bearer ${mintScheduledRunsToken([team.id])}` })
                .send({ runs: [{ team_id: team.id, hog_flow_id: scheduleHogFlow.id }] })
            broken.mockRestore()

            expect(res.status).toEqual(status)
            expect(hogflowQueue.queued).toEqual([])
        })
    })

    describe('hogflow in-flight count', () => {
        let countHogFlow: HogFlow
        let mockCountInFlightJobs: jest.Mock

        beforeEach(async () => {
            mockCountInFlightJobs = jest
                .fn()
                .mockResolvedValue({ count: 3, byAction: { delay_1: 2 }, positionUnknown: 1 })
            api['batchResolverProducer'] = fakeJobProducer({ countInFlightJobs: mockCountInFlightJobs })

            countHogFlow = await insertHogFlow({
                id: new UUIDT().toString(),
                name: 'test in-flight count hog flow',
                status: 'active',
                version: 1,
                exit_condition: 'exit_on_conversion',
                edges: [],
                actions: [],
                trigger: {
                    type: 'event',
                    filters: {},
                },
            })
        })

        afterEach(() => {
            api['batchResolverProducer'] = null
        })

        it('returns the in-flight job count for a workflow', async () => {
            const res = await supertest(app).get(
                `/api/projects/${countHogFlow.team_id}/hog_flows/${countHogFlow.id}/in_flight_count`
            )

            expect(res.status).toEqual(200)
            expect(res.body).toEqual({ count: 3, by_action: { delay_1: 2 }, position_unknown: 1 })
            expect(mockCountInFlightJobs).toHaveBeenCalledWith(countHogFlow.team_id, countHogFlow.id)
        })

        it('errors if missing hog flow', async () => {
            const res = await supertest(app).get(
                `/api/projects/${countHogFlow.team_id}/hog_flows/${new UUIDT().toString()}/in_flight_count`
            )

            expect(res.status).toEqual(404)
            expect(res.body.error).toEqual('Workflow not found')
        })

        it("errors when requesting another team's hog flow", async () => {
            const otherTeamId = await createTeam(hub.postgres, team.organization_id)

            const res = await supertest(app).get(
                `/api/projects/${otherTeamId}/hog_flows/${countHogFlow.id}/in_flight_count`
            )

            expect(res.status).toEqual(404)
            expect(res.body.error).toEqual('Workflow not found')
            expect(mockCountInFlightJobs).not.toHaveBeenCalled()
        })

        it('errors if the cyclotron producer is not configured', async () => {
            api['batchResolverProducer'] = null

            const res = await supertest(app).get(
                `/api/projects/${countHogFlow.team_id}/hog_flows/${countHogFlow.id}/in_flight_count`
            )

            expect(res.status).toEqual(503)
        })
    })

    describe('hogflow reschedule parked', () => {
        let rescheduleHogFlow: HogFlow
        let mockRescheduleParkedJobs: jest.Mock
        const sweepFloor = new Date('2025-06-01T00:10:00.000Z')
        const sweepUntil = new Date('2025-06-01T00:40:00.000Z')

        // Mirrors Django's mint (posthog/plugins/plugin_server_api.py) with the shared dev/test key.
        const mintToken = (teamId: number, hogFlowId: string, secret = 'local-dev-workflows-reschedule-jwt') =>
            jwt.sign({ team_id: teamId, hog_flow_id: hogFlowId }, secret, {
                audience: 'posthog:workflows:reschedule_parked',
                expiresIn: '2m',
            })
        const authFor = (teamId: number, hogFlowId: string) => ({
            Authorization: `Bearer ${mintToken(teamId, hogFlowId)}`,
        })

        beforeEach(async () => {
            mockRescheduleParkedJobs = jest.fn().mockResolvedValue({
                swept: 5,
                remaining: 2,
                done: false,
                sweepFloor,
                sweepUntil,
            })
            api['batchResolverProducer'] = fakeJobProducer({ rescheduleParkedJobs: mockRescheduleParkedJobs })

            rescheduleHogFlow = await insertHogFlow({
                id: new UUIDT().toString(),
                name: 'test reschedule hog flow',
                status: 'active',
                version: 1,
                exit_condition: 'exit_on_conversion',
                edges: [],
                actions: [],
                trigger: {
                    type: 'event',
                    filters: {},
                },
            })
        })

        afterEach(() => {
            api['batchResolverProducer'] = null
        })

        it('runs a sweep slice and returns the bounds for follow-up slices', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${rescheduleHogFlow.team_id}/hog_flows/${rescheduleHogFlow.id}/reschedule_parked`)
                .set(authFor(rescheduleHogFlow.team_id, rescheduleHogFlow.id))
                .send({ action_ids: ['delay_1', 'wait_1'] })

            expect(res.status).toEqual(200)
            expect(res.body).toEqual({
                swept: 5,
                remaining: 2,
                done: false,
                sweep_floor: sweepFloor.toISOString(),
                sweep_until: sweepUntil.toISOString(),
            })
            expect(mockRescheduleParkedJobs).toHaveBeenCalledWith({
                teamId: rescheduleHogFlow.team_id,
                functionId: rescheduleHogFlow.id,
                actionIds: ['delay_1', 'wait_1'],
                sweepFloor: undefined,
                sweepUntil: undefined,
            })
        })

        it('parses passed-through bounds into dates', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${rescheduleHogFlow.team_id}/hog_flows/${rescheduleHogFlow.id}/reschedule_parked`)
                .set(authFor(rescheduleHogFlow.team_id, rescheduleHogFlow.id))
                .send({
                    action_ids: ['delay_1'],
                    sweep_floor: sweepFloor.toISOString(),
                    sweep_until: sweepUntil.toISOString(),
                })

            expect(res.status).toEqual(200)
            expect(mockRescheduleParkedJobs).toHaveBeenCalledWith(expect.objectContaining({ sweepFloor, sweepUntil }))
        })

        it.each([
            ['missing action_ids', {}],
            ['empty action_ids', { action_ids: [] }],
            ['non-string action_ids', { action_ids: [42] }],
            ['too many action_ids', { action_ids: Array.from({ length: 101 }, (_, i) => `a${i}`) }],
            ['unparseable bounds', { action_ids: ['a'], sweep_floor: 'nope', sweep_until: 'nope' }],
            ['only one bound', { action_ids: ['a'], sweep_floor: '2025-06-01T00:10:00.000Z' }],
            [
                'floor after until',
                {
                    action_ids: ['a'],
                    sweep_floor: '2025-06-01T00:40:00.000Z',
                    sweep_until: '2025-06-01T00:10:00.000Z',
                },
            ],
        ])('rejects a bad body: %s', async (_desc, body) => {
            const res = await supertest(app)
                .post(`/api/projects/${rescheduleHogFlow.team_id}/hog_flows/${rescheduleHogFlow.id}/reschedule_parked`)
                .set(authFor(rescheduleHogFlow.team_id, rescheduleHogFlow.id))
                .send(body)

            expect(res.status).toEqual(400)
            expect(mockRescheduleParkedJobs).not.toHaveBeenCalled()
        })

        it("errors when requesting another team's hog flow", async () => {
            const otherTeamId = await createTeam(hub.postgres, team.organization_id)

            const res = await supertest(app)
                .post(`/api/projects/${otherTeamId}/hog_flows/${rescheduleHogFlow.id}/reschedule_parked`)
                .set(authFor(otherTeamId, rescheduleHogFlow.id))
                .send({ action_ids: ['delay_1'] })

            expect(res.status).toEqual(404)
            expect(mockRescheduleParkedJobs).not.toHaveBeenCalled()
        })

        it.each([
            ['no token', () => ({})],
            [
                'a token signed with the wrong key',
                () => ({
                    Authorization: `Bearer ${mintToken(rescheduleHogFlow.team_id, rescheduleHogFlow.id, 'wrong-key')}`,
                }),
            ],
            [
                "another workflow's token",
                () => ({ Authorization: `Bearer ${mintToken(rescheduleHogFlow.team_id, new UUIDT().toString())}` }),
            ],
            [
                "another team's token",
                () => ({ Authorization: `Bearer ${mintToken(rescheduleHogFlow.team_id + 1, rescheduleHogFlow.id)}` }),
            ],
        ])('rejects a request with %s', async (_desc, headers) => {
            const res = await supertest(app)
                .post(`/api/projects/${rescheduleHogFlow.team_id}/hog_flows/${rescheduleHogFlow.id}/reschedule_parked`)
                .set(headers())
                .send({ action_ids: ['delay_1'] })

            expect(res.status).toEqual(401)
            expect(mockRescheduleParkedJobs).not.toHaveBeenCalled()
        })

        it('fails closed when the reschedule JWT key is not provisioned', async () => {
            const savedJwt = api['rescheduleJwt']
            api['rescheduleJwt'] = new ScopedServiceJwt(PosthogJwtAudience.WORKFLOWS_RESCHEDULE_PARKED, '')
            try {
                const res = await supertest(app)
                    .post(
                        `/api/projects/${rescheduleHogFlow.team_id}/hog_flows/${rescheduleHogFlow.id}/reschedule_parked`
                    )
                    .set(authFor(rescheduleHogFlow.team_id, rescheduleHogFlow.id))
                    .send({ action_ids: ['delay_1'] })

                expect(res.status).toEqual(503)
                expect(mockRescheduleParkedJobs).not.toHaveBeenCalled()
            } finally {
                api['rescheduleJwt'] = savedJwt
            }
        })

        it('errors if the cyclotron producer is not configured', async () => {
            api['batchResolverProducer'] = null

            const res = await supertest(app)
                .post(`/api/projects/${rescheduleHogFlow.team_id}/hog_flows/${rescheduleHogFlow.id}/reschedule_parked`)
                .send({ action_ids: ['delay_1'] })

            expect(res.status).toEqual(503)
        })
    })

    describe('liquid validation', () => {
        const mintLiquidToken = (
            teamId: number,
            {
                secret = 'local-dev-cdp-liquid-validate-jwt',
                audience = 'posthog:cdp:liquid_validate',
                expiresIn = '2m' as jwt.SignOptions['expiresIn'] | null,
            } = {}
        ) => jwt.sign({ team_id: teamId }, secret, expiresIn === null ? { audience } : { audience, expiresIn })
        const values = { body: { nested: { name: '{% invalid %}' } }, url: '{{ event.event }}' }

        it('answers a Django-minted token with the error of each broken input', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/liquid/validate`)
                .set({ Authorization: `Bearer ${mintLiquidToken(team.id)}` })
                .send({ values })

            expect(res.status).toEqual(200)
            expect(res.body).toEqual({
                errors: { body: expect.stringContaining('Liquid template error at "nested.name"') },
            })
        })

        it('reports an input named __proto__ like any other', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/liquid/validate`)
                .set({ Authorization: `Bearer ${mintLiquidToken(team.id)}`, 'Content-Type': 'application/json' })
                .send('{"values": {"__proto__": "{% if %}"}}')

            expect(res.status).toEqual(200)
            expect(Object.keys(res.body.errors)).toEqual(['__proto__'])
        })

        it('refuses a request over the parse budget', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/liquid/validate`)
                .set({ Authorization: `Bearer ${mintLiquidToken(team.id)}` })
                .send({ values: { list: Array(100_001).fill('a') } })

            expect(res.status).toEqual(413)
        })

        it.each([
            ['no token', () => ({})],
            [
                'a token signed with the wrong key',
                () => ({ Authorization: `Bearer ${mintLiquidToken(team.id, { secret: 'wrong-key' })}` }),
            ],
            [
                "another route's token",
                () => ({
                    Authorization: `Bearer ${mintLiquidToken(team.id, { audience: 'posthog:workflows:cancel_invocations' })}`,
                }),
            ],
            ["another team's token", () => ({ Authorization: `Bearer ${mintLiquidToken(team.id + 1)}` })],
            [
                'a token without an exp claim',
                () => ({ Authorization: `Bearer ${mintLiquidToken(team.id, { expiresIn: null })}` }),
            ],
        ])('rejects a request with %s', async (_desc, headers) => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/liquid/validate`)
                .set(headers())
                .send({ values })

            expect(res.status).toEqual(401)
        })

        it('fails closed when the key is not provisioned', async () => {
            const unkeyedApi = new CdpApi(
                { ...hub, CDP_LIQUID_VALIDATE_JWT_SECRET: '' },
                { ...cdpDeps, emailAttachmentsValkey: null },
                { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() }
            )
            const unkeyedApp = setupExpressApp()
            unkeyedApp.use('/', unkeyedApi.router())
            const unkeyedServer = unkeyedApp.listen(0, () => {})
            try {
                const res = await supertest(unkeyedApp)
                    .post(`/api/projects/${team.id}/liquid/validate`)
                    .set({ Authorization: `Bearer ${mintLiquidToken(team.id)}` })
                    .send({ values })

                expect(res.status).toEqual(503)
            } finally {
                unkeyedServer.close()
                await unkeyedApi.stop()
            }
        })
    })

    describe('workflow step resume', () => {
        let mockResumeParkedSteps: jest.Mock
        const jobId = new UUIDT().toString().toLowerCase()
        const originKey = `${jobId}:task_node:3`
        const body = { origin_key: originKey, status: 'completed', result: { final_message: 'done' } }

        // Raw audience literal and Python claim names: the wire contract with Django's
        // WORKFLOWS_STEP_RESUME_JWT_PURPOSE, so drift on either side breaks here.
        const mintResumeToken = (
            teamId: number,
            key: string,
            { secret = 'local-dev-workflows-step-resume-jwt', audience = 'posthog:workflows:step_resume' } = {}
        ) => jwt.sign({ team_id: teamId, origin_key: key }, secret, { audience, expiresIn: '2m' })
        const resumeAuth = (teamId: number, key: string) => ({
            Authorization: `Bearer ${mintResumeToken(teamId, key)}`,
        })

        beforeEach(() => {
            mockResumeParkedSteps = jest.fn().mockResolvedValue(new Map([[jobId, 'delivered']]))
            api['batchResolverProducer'] = fakeJobProducer({ resumeParkedSteps: mockResumeParkedSteps })
        })

        afterEach(() => {
            api['batchResolverProducer'] = null
        })

        it('accepts a Django-minted token and wakes the parked step', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/workflow_steps/resume`)
                .set(resumeAuth(team.id, originKey))
                .send(body)

            expect(res.status).toEqual(200)
            expect(res.body).toEqual({ outcome: 'delivered' })
            expect(mockResumeParkedSteps).toHaveBeenCalledWith(team.id, [{ ...body, jobId, actionId: 'task_node' }])
        })

        it('asks the caller to retry while the worker still holds the job', async () => {
            mockResumeParkedSteps.mockResolvedValue(new Map([[jobId, 'job_running']]))

            const res = await supertest(app)
                .post(`/api/projects/${team.id}/workflow_steps/resume`)
                .set(resumeAuth(team.id, originKey))
                .send(body)

            expect(res.status).toEqual(409)
            expect(res.body).toEqual({ outcome: 'job_running' })
        })

        it.each([
            ['no token', () => ({})],
            [
                'a token signed with the wrong key',
                () => ({ Authorization: `Bearer ${mintResumeToken(team.id, originKey, { secret: 'wrong-key' })}` }),
            ],
            [
                "another step's token",
                () => ({ Authorization: `Bearer ${mintResumeToken(team.id, `${jobId}:task_node:2`)}` }),
            ],
            ["another team's token", () => ({ Authorization: `Bearer ${mintResumeToken(team.id + 1, originKey)}` })],
            [
                'a cancel-audience token',
                () => ({
                    Authorization: `Bearer ${mintResumeToken(team.id, originKey, {
                        audience: 'posthog:workflows:cancel_invocations',
                    })}`,
                }),
            ],
        ])('rejects a request with %s', async (_desc, headers) => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/workflow_steps/resume`)
                .set(headers())
                .send(body)

            expect(res.status).toEqual(401)
            expect(mockResumeParkedSteps).not.toHaveBeenCalled()
        })

        it('rejects a body whose origin key is not a dispatch key', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/workflow_steps/resume`)
                .set(resumeAuth(team.id, 'nope'))
                .send({ ...body, origin_key: 'nope' })

            expect(res.status).toEqual(400)
            expect(mockResumeParkedSteps).not.toHaveBeenCalled()
        })

        it('fails closed when the step resume JWT key is not provisioned', async () => {
            const savedJwt = api['stepResumeJwt']
            api['stepResumeJwt'] = new ScopedServiceJwt(PosthogJwtAudience.WORKFLOWS_STEP_RESUME, '')
            try {
                const res = await supertest(app)
                    .post(`/api/projects/${team.id}/workflow_steps/resume`)
                    .set(resumeAuth(team.id, originKey))
                    .send(body)

                expect(res.status).toEqual(503)
                expect(mockResumeParkedSteps).not.toHaveBeenCalled()
            } finally {
                api['stepResumeJwt'] = savedJwt
            }
        })
    })

    describe('transactional email', () => {
        let mockQueueInvocations: jest.Mock
        let hogFlow: HogFlow
        const body = {
            to: 'user@example.com',
            distinct_id: 'distinct_A_1',
            variables: { reset_link: 'https://example.com/reset' },
        }

        // Raw audience literal and Python claim names: the wire contract with Django's
        // WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_PURPOSE, so drift on either side breaks here.
        const mintToken = (
            teamId: number,
            hogFlowId: string,
            {
                secret = 'local-dev-workflows-transactional-email-jwt',
                audience = 'posthog:workflows:send_transactional_email',
                claims = {},
            }: { secret?: string; audience?: string; claims?: Record<string, string> } = {}
        ) => jwt.sign({ team_id: teamId, hog_flow_id: hogFlowId, ...claims }, secret, { audience, expiresIn: '2m' })
        const tokenFor = (route: string, teamId: number, hogFlowId: string) =>
            mintToken(teamId, hogFlowId, route.endsWith('/send') ? { claims: { kind: 'code_send' } } : {})

        const transactionalFlow = (
            trigger: 'api' | 'schedule',
            status: HogFlow['status'],
            category: 'transactional' | 'marketing' = 'transactional',
            inputs: Record<string, CyclotronInputType> = {}
        ): HogFlow =>
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus(status)
                .withExitCondition('exit_only_at_end')
                .withWorkflow({
                    actions: {
                        trigger: { type: 'trigger', config: { type: trigger } },
                        email: {
                            type: 'function_email',
                            config: { template_id: 'template-email', inputs, message_category_type: category },
                        },
                    },
                    edges: [{ from: 'trigger', to: 'email', type: 'continue' }],
                })
                .build()

        // The alerts on this endpoint key on these outcome labels.
        const outcomeCount = async (outcome: string): Promise<number> =>
            (await transactionalEmailRequestsTotal.get()).values
                .filter((v) => v.labels.outcome === outcome && v.labels.route === 'single')
                .reduce((total, v) => total + v.value, 0)
        const stageCounts = async (): Promise<Record<string, number>> =>
            Object.fromEntries(
                (await transactionalEmailStageDurationMs.get()).values
                    .filter(
                        (v) =>
                            v.metricName === 'cdp_transactional_email_stage_duration_ms_count' &&
                            v.labels.route === 'single'
                    )
                    .map((v) => [String(v.labels.stage), v.value])
            )
        const stageCountChanges = (before: Record<string, number>, after: Record<string, number>) =>
            Object.fromEntries(
                Object.entries(after)
                    .map(([stage, count]) => [stage, count - (before[stage] ?? 0)])
                    .filter(([, change]) => change !== 0)
            )

        const send = (flowId: string, headers: Record<string, string>, payload: Record<string, unknown> = body) =>
            supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${flowId}/transactional_email`)
                .set(headers)
                .send(payload)

        let produceOutput: jest.SpyInstance
        let emailStatusRecords: () => Buffer[]
        const publishHogFlowReload = async (hogFlowId: string): Promise<void> => {
            const delivered = new Promise<void>((resolve) =>
                hub.pubSub.on<{ hogFlowIds: string[] }>('reload-hog-flows', ({ hogFlowIds }) => {
                    if (hogFlowIds.includes(hogFlowId)) {
                        resolve()
                    }
                })
            )
            await hub.pubSub.publish('reload-hog-flows', JSON.stringify({ teamId: team.id, hogFlowIds: [hogFlowId] }))
            await delivered
        }
        const emailStatusRows = (): Record<string, unknown>[] =>
            emailStatusRecords().flatMap((value) =>
                value
                    .toString()
                    .split('\n')
                    .map((row) => parseJSON(row))
            )

        const sendAccepted = (flowId: string, payload: Record<string, unknown>) =>
            supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${flowId}/transactional_email/send`)
                .set({ Authorization: `Bearer ${tokenFor('transactional_email/send', team.id, flowId)}` })
                .send(payload)

        const sendOn = (
            route: string,
            flowId: string,
            headers: Record<string, string>,
            payload: Record<string, unknown>
        ) => supertest(app).post(`/api/projects/${team.id}/hog_flows/${flowId}/${route}`).set(headers).send(payload)

        const inDays = (days: number): string => new Date(Date.now() + days * DAY_MS).toISOString()
        const toClickHouseTime = (date: Date): string => date.toISOString().replace('T', ' ').replace('Z', '000')

        let queue: CyclotronJobQueuePostgresV2
        let manager: CyclotronV2Manager
        let cyclotron: Pool

        beforeAll(async () => {
            queue = new CyclotronJobQueuePostgresV2(100, hub)
            await queue.startAsProducer()
            manager = new CyclotronV2Manager({
                pool: { dbUrl: hub.CYCLOTRON_NODE_DATABASE_URL! },
                depthLimit: 1_000_000,
                ...CYCLOTRON_QUEUE_ROLES,
            })
            await manager.connect()
            cyclotron = new Pool({ connectionString: hub.CYCLOTRON_NODE_DATABASE_URL })
        })

        afterAll(async () => {
            await queue.stopProducer()
            await manager.disconnect()
            await cyclotron.end()
        })

        const useRealQueue = async (): Promise<void> => {
            await cyclotron.query(`DELETE FROM cyclotron_jobs WHERE queue_name = 'email'`)
            api['transactionalEmail']['hogflowQueue'] = queue
            api['transactionalEmail']['batchResolverProducer'] = manager
        }

        const storedJob = async (id: string) =>
            (await cyclotron.query('SELECT status, scheduled, priority, state FROM cyclotron_jobs WHERE id = $1', [id]))
                .rows[0]

        const idsAnEmailWorkerClaims = async (): Promise<string[]> => {
            const worker = new CyclotronV2Worker({
                pool: { dbUrl: hub.CYCLOTRON_NODE_DATABASE_URL! },
                queueName: 'email',
                fairDequeueQueues: CYCLOTRON_QUEUE_ROLES.fairDequeueQueues,
                batchMaxSize: 100,
                pollDelayMs: 10,
                includeEmptyBatches: true,
            })
            let claimed: string[] = []
            await new Promise<void>((resolve, reject) => {
                worker
                    // eslint-disable-next-line @typescript-eslint/require-await
                    .connect(async (batch) => {
                        claimed = batch.map((job) => job.id)
                        resolve()
                    })
                    .catch(reject)
            })
            await worker.disconnect()
            return claimed
        }

        const codeSend = {
            content: { subject: 'Reset your password', html: '<p>Hi {{ variables.name }}</p>', text: 'Hi' },
            from: { integrationId: 12, email: 'security@example.com', name: 'Example' },
            replyTo: ['help@example.com'],
            tracking: { captureEngagement: true },
        }

        // The intake consumer's insert, onto the queue of the API that produced the run, so each run is in Cyclotron
        // before the route answers, as the sync path left it.
        const encodedRuns: EncodedIntakeRun[] = []
        const consumeIntake = async (runIntake: RunIntake, runId: string): Promise<void> => {
            const record = encodedRuns.filter((run) => run.runId === runId).at(-1)?.message
            if (!record) {
                return
            }
            const hogflowQueue: IdempotentJobQueue = runIntake['deps'].hogflowQueue as IdempotentJobQueue
            const opener = new EncryptedFields(hub.CDP_SEALED_STATE_KEYS)
            await insertIntakeBatch(
                [
                    {
                        ...record,
                        topic: 'cdp_intake_transactional_email',
                        partition: 0,
                        offset: 0,
                        size: 0,
                    } as unknown as Message,
                ],
                {
                    cyclotron: {
                        createJobsIdempotently: async (inputs: CyclotronV2IdempotentJobInit[]) =>
                            (
                                await hogflowQueue.queueInvocationsIdempotently(
                                    inputs.map(({ job, fingerprint, reply }) => ({
                                        invocation: v2JobToInvocation(
                                            {
                                                ...job,
                                                functionId: job.functionId ?? null,
                                                priority: job.priority ?? 0,
                                                parentRunId: job.parentRunId ?? null,
                                                state: job.state ?? null,
                                                cancelRequestedAt: null,
                                                scheduled: DateTime.fromJSDate(job.scheduled ?? new Date()),
                                                created: DateTime.now(),
                                            },
                                            opener
                                        ),
                                        fingerprint,
                                        reply,
                                    }))
                                )
                            ).map(({ outcome }) => outcome),
                    },
                    deadLetters: { recordMessageFailure: () => false, produceForBatch: () => Promise.resolve() },
                    invocationResults: api['invocationResultsService'].invocationResultsRowsService,
                    emailStatus: api['transactionalEmail']['emailStatusService'],
                    stateOpener: opener,
                },
                { kind: 'transactional-email', claimRetry: { initialDelayMs: 0, maxElapsedMs: 0 } }
            )
            await api['transactionalEmail']['emailStatusService'].flush()
        }

        beforeEach(async () => {
            encodedRuns.length = 0
            const encode = IntakeProducer.prototype.encode
            jest.spyOn(IntakeProducer.prototype, 'encode').mockImplementation(function (this: IntakeProducer, run) {
                const encoded = encode.call(this, run)
                if (typeof encoded !== 'string') {
                    encodedRuns.push(encoded)
                }
                return encoded
            })
            produceOutput = jest.spyOn(api['transactionalEmail']['emailStatusService']['outputs'], 'produce')
            emailStatusRecords = kafkaRecordsOn(api['config'].EMAIL_STATUS_TOPIC)
            const produce = RunIntake.prototype.produce
            jest.spyOn(RunIntake.prototype, 'produce').mockImplementation(async function (this: RunIntake, ...args) {
                const produced = await produce.apply(this, args)
                if (produced === 'accepted') {
                    await consumeIntake(this, args[0].invocation.id)
                }
                return produced
            })
            mockQueueInvocations = jest.fn().mockResolvedValue(undefined)
            api['transactionalEmail']['hogflowQueue'] = Object.assign(createMockJobQueue(), {
                queueInvocations: mockQueueInvocations,
            })
            hogFlow = await insertHogFlow(transactionalFlow('api', 'active'))
        })

        afterEach(() => {
            jest.restoreAllMocks()
        })

        describe('through the intake topic', () => {
            const authorized = () => ({ Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` })
            const producedTo = (prefix: string) =>
                produceOutput.mock.calls.filter(([output]) => output.startsWith(prefix)).map(([, message]) => message)

            let sealedStateKeys = ''
            beforeEach(() => {
                sealedStateKeys = api['config'].CDP_SEALED_STATE_KEYS
            })
            afterEach(() => {
                api['config'].CDP_SEALED_STATE_KEYS = sealedStateKeys
            })

            it('answers 503 intake_unavailable when the broker refuses the run', async () => {
                produceOutput.mockImplementation((output: string) =>
                    output === 'cdp_intake_msk_transactional_email'
                        ? Promise.reject(new Error('Broker: Not enough in-sync replicas'))
                        : Promise.resolve()
                )

                const res = await send(hogFlow.id, authorized())

                expect(res.status).toEqual(503)
                expect(res.body).toEqual({ error: 'intake_unavailable' })
            })

            it('answers 413 for a send too large for the intake topic', async () => {
                const res = await sendAccepted(hogFlow.id, {
                    ...body,
                    send: { ...codeSend, content: { ...codeSend.content, html: 'x'.repeat(2 * 1024 * 1024) } },
                })

                expect(res.status).toEqual(413)
                expect(producedTo('cdp_intake_')).toEqual([])
            })

            it('replays a keyed retry from its claim without producing it again', async () => {
                const headers = authorized()
                const keyed = { ...body, idempotency_key: `key-${new UUIDT().toString()}` }
                const first = await send(hogFlow.id, headers, keyed)

                const retry = await send(hogFlow.id, headers, keyed)

                expect(retry.status).toEqual(202)
                expect(retry.body).toMatchObject({ invocation_id: first.body.invocation_id, replayed: true })
                expect(producedTo('cdp_intake_')).toHaveLength(1)
            })

            it.each([
                ['sealing is off', false, false, 1],
                ['sealing is on and the send is keyed', true, true, 1],
                ['sealing is on and the send has no key', true, false, 1],
            ])('produces a sensitive send when %s', async (_name, sealing, keyed, produced) => {
                api['config'].CDP_SEALED_STATE_KEYS = sealing ? sealedStateKeys : ''

                const res = await sendAccepted(hogFlow.id, {
                    ...body,
                    ...(keyed ? { idempotency_key: `key-${new UUIDT().toString()}` } : {}),
                    send: { ...codeSend, sensitive: true },
                })

                expect(res.status).toEqual(202)
                expect(producedTo('cdp_intake_msk_transactional_email')).toHaveLength(produced)
            })

            it('produces a keyed send when its claim lookup does not answer in time', async () => {
                jest.spyOn(api['transactionalEmail']['hogflowQueue'], 'findIdempotencyKeys').mockReturnValue(
                    new Promise(() => {})
                )

                const res = await send(hogFlow.id, authorized(), {
                    ...body,
                    idempotency_key: `key-${new UUIDT().toString()}`,
                })

                expect(res.status).toEqual(202)
                expect(producedTo('cdp_intake_msk_transactional_email')).toHaveLength(1)
            })

            it('produces a send when its refusal checks do not answer in time', async () => {
                jest.spyOn(
                    api['transactionalEmail']['teamWorkflowsConfigService'],
                    'getEmailSendingSuspension'
                ).mockReturnValue(new Promise(() => {}))

                const res = await send(hogFlow.id, authorized())

                expect(res.status).toEqual(202)
                expect(producedTo('cdp_intake_msk_transactional_email')).toHaveLength(1)
            })

            it('still refuses a marketing send over quota when its other refusal checks do not answer in time', async () => {
                jest.spyOn(
                    api['transactionalEmail']['teamWorkflowsConfigService'],
                    'getEmailSendingSuspension'
                ).mockReturnValue(new Promise(() => {}))
                jest.spyOn(api['deps'].quotaLimiting, 'isTeamQuotaLimited').mockResolvedValue(true)
                const marketingFlow = await insertHogFlow(transactionalFlow('api', 'active', 'marketing'))

                const res = await send(marketingFlow.id, {
                    Authorization: `Bearer ${mintToken(team.id, marketingFlow.id)}`,
                })

                expect(res.status).toEqual(429)
                expect(producedTo('cdp_intake_msk_transactional_email')).toEqual([])
            })
        })

        it('queues one run on the email fast lane with the recipient and the data', async () => {
            const queueAppMetric = jest.spyOn(api['invocationResultsService'].monitoringService, 'queueAppMetric')
            const queuedBefore = await outcomeCount('queued')
            const stagesBefore = await stageCounts()

            const res = await send(hogFlow.id, { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` })

            expect(res.status).toEqual(202)
            expect(res.body).toEqual({
                status: 'queued',
                invocation_id: expect.any(String),
                scheduled_at: null,
                replayed: false,
                attachment_count: 0,
                attachment_bytes: 0,
            })
            expect(await outcomeCount('queued')).toEqual(queuedBefore + 1)
            // Without an Idempotency-Key the request makes no idempotency call.
            expect(stageCountChanges(stagesBefore, await stageCounts())).toEqual({
                auth: 1,
                validate: 1,
                load: 1,
                build: 1,
                checks: 1,
                intake_produce: 1,
                total: 1,
            })
            expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
            const [invocation] = mockQueueInvocations.mock.calls[0][0]
            expect(invocation).toMatchObject({
                id: res.body.invocation_id,
                teamId: team.id,
                functionId: hogFlow.id,
                queue: 'email',
                queuePriority: 0,
                state: {
                    event: { distinct_id: 'distinct_A_1', properties: { to: 'user@example.com' } },
                    variables: { reset_link: 'https://example.com/reset' },
                    triggerMetricPending: true,
                    acceptedAt: expect.stringMatching(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/),
                },
            })
            // The email worker counts the run as triggered, so a count here would count it twice.
            expect(queueAppMetric).not.toHaveBeenCalledWith(
                expect.objectContaining({ metric_name: 'triggered' }),
                expect.anything()
            )
            expect(emailStatusRows()).toEqual([
                expect.objectContaining({
                    team_id: team.id,
                    message_id: res.body.invocation_id,
                    status: 'queued',
                    recipient: 'user@example.com',
                    function_id: hogFlow.id,
                }),
            ])
        })

        describe('with an idempotency key', () => {
            let keyed: Record<string, unknown>
            const sendKeyed = (payload: Record<string, unknown> = keyed) =>
                send(hogFlow.id, { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` }, payload)
            const sendKeyedOn = (route: 'transactional_email' | 'transactional_email/send', payload: object) =>
                supertest(app)
                    .post(`/api/projects/${team.id}/hog_flows/${hogFlow.id}/${route}`)
                    .set({ Authorization: `Bearer ${tokenFor(route, team.id, hogFlow.id)}` })
                    .send({ ...payload, idempotency_key: keyed.idempotency_key })
            const changedContent = { ...codeSend, content: { ...codeSend.content, subject: 'Your new code' } }
            const otherSenderId = codeSend.from.integrationId + 3
            const addresslessSend = { ...codeSend, from: { integrationId: codeSend.from.integrationId } }

            beforeEach(() => {
                mockProducerObserver.resetKafkaProducer()
                keyed = { ...body, idempotency_key: `key-${new UUIDT().toString()}` }
            })

            it.each([
                ['a template send', 'transactional_email', body, body],
                ['a code send', 'transactional_email/send', { ...body, send: codeSend }, { ...body, send: codeSend }],
                [
                    'a code send after its named address resolved to another sender',
                    'transactional_email/send',
                    { ...body, send: codeSend },
                    { ...body, send: { ...codeSend, from: { ...codeSend.from, integrationId: otherSenderId } } },
                ],
                [
                    'a code send without a from address after it resolved to another sender',
                    'transactional_email/send',
                    { ...body, send: addresslessSend },
                    { ...body, send: { ...addresslessSend, from: { integrationId: otherSenderId } } },
                ],
            ] as const)(
                'returns the first send for a retry of %s and queues nothing new',
                async (_desc, route, first, retry) => {
                    const queue = new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)
                    const cyclotron = new Pool({ connectionString: hub.CYCLOTRON_NODE_DATABASE_URL })
                    await queue.startAsProducer()
                    api['transactionalEmail']['hogflowQueue'] = queue
                    try {
                        const sent = await sendKeyedOn(route, first)
                        const replayed = await sendKeyedOn(route, retry)

                        expect(sent.status).toEqual(202)
                        expect(sent.body).toMatchObject({ replayed: false })
                        expect(replayed.status).toEqual(202)
                        expect(replayed.body).toEqual({ ...sent.body, replayed: true })
                        const { rows } = await cyclotron.query('SELECT id FROM cyclotron_jobs WHERE function_id = $1', [
                            hogFlow.id,
                        ])
                        expect(rows.map((row) => row.id)).toEqual([sent.body.invocation_id])
                        await waitForExpect(() =>
                            expect(
                                mockProducerObserver
                                    .getProducedKafkaMessagesForTopic(KAFKA_EMAIL_STATUS)
                                    .filter(({ key }) => key === sent.body.invocation_id)
                            ).toEqual([
                                expect.objectContaining({
                                    value: expect.objectContaining({ status: 'queued' }),
                                }),
                            ])
                        )
                    } finally {
                        await queue.stopProducer()
                        await cyclotron.end()
                    }
                }
            )

            it.each([
                [
                    'another recipient',
                    ['transactional_email', body],
                    ['transactional_email', { ...body, to: 'someone-else@example.com' }],
                ],
                [
                    'changed content',
                    ['transactional_email/send', { ...body, send: codeSend }],
                    ['transactional_email/send', { ...body, send: changedContent }],
                ],
                [
                    'the other route',
                    ['transactional_email', body],
                    ['transactional_email/send', { ...body, send: codeSend }],
                ],
                [
                    'another named sender',
                    ['transactional_email/send', { ...body, send: codeSend }],
                    [
                        'transactional_email/send',
                        { ...body, send: { ...codeSend, from: { ...codeSend.from, email: 'alerts@example.com' } } },
                    ],
                ],
                [
                    'a changed cc',
                    ['transactional_email/send', { ...body, send: { ...codeSend, cc: ['manager@example.com'] } }],
                    ['transactional_email/send', { ...body, send: { ...codeSend, cc: ['someone-else@example.com'] } }],
                ],
            ] as const)(
                'rejects the key for a request with %s',
                async (_desc, [firstRoute, first], [route, payload]) => {
                    await sendKeyedOn(firstRoute, first)

                    const res = await sendKeyedOn(route, payload)

                    expect(res.status).toEqual(422)
                    expect(res.body).toEqual({ error: 'idempotency_key_reused' })
                    expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
                }
            )

            it('replays to a retry that arrives while the first request is still queueing', async () => {
                let finishQueueing: () => void = () => {}
                mockQueueInvocations.mockImplementationOnce(
                    () => new Promise<void>((resolve) => (finishQueueing = resolve))
                )
                const first = sendKeyed().then((res) => res)
                await waitForExpect(() => expect(mockQueueInvocations).toHaveBeenCalledTimes(1))

                const retry = sendKeyed().then((res) => res)
                finishQueueing()

                expect((await retry).status).toEqual(202)
                expect((await retry).body).toEqual({ ...(await first).body, replayed: true })
                expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
            })

            it('lets a retry send when the first request failed to queue', async () => {
                mockQueueInvocations.mockRejectedValueOnce(new Error('queue down'))

                const first = await sendKeyed()
                const retry = await sendKeyed()

                expect(first.status).toEqual(500)
                expect(retry.status).toEqual(202)
                expect(retry.body).toMatchObject({ replayed: false })
                expect(mockQueueInvocations).toHaveBeenCalledTimes(2)
            })

            it('returns the first scheduled send for a retry that names the same time in another offset', async () => {
                const scheduledAt = new Date(Date.now() + 2 * DAY_MS)
                scheduledAt.setUTCMilliseconds(0)
                const inBerlin = new Date(scheduledAt.getTime() + 2 * 60 * 60 * 1000)
                    .toISOString()
                    .replace('.000Z', '+02:00')

                const first = await sendKeyedOn('transactional_email', {
                    ...body,
                    scheduled_at: scheduledAt.toISOString(),
                })
                const retry = await sendKeyedOn('transactional_email', { ...body, scheduled_at: inBerlin })

                expect(retry.status).toEqual(202)
                expect(retry.body).toEqual({ ...first.body, replayed: true })
                const scheduledRow = expect.objectContaining({
                    message_id: first.body.invocation_id,
                    status: 'scheduled',
                    recipient: body.to,
                    scheduled_at: toClickHouseTime(scheduledAt),
                })
                expect(emailStatusRows()).toEqual([scheduledRow])
            })

            it('frees the key when the scheduled time is too far ahead', async () => {
                const tooFar = await sendKeyedOn('transactional_email', { ...body, scheduled_at: inDays(31) })
                const retry = await sendKeyedOn('transactional_email', { ...body, scheduled_at: inDays(2) })

                expect(tooFar.status).toEqual(400)
                expect(retry.status).toEqual(202)
                expect(retry.body).toMatchObject({ status: 'scheduled', replayed: false })
            })

            describe('claimed in the cyclotron database', () => {
                const jobsOfFlow = async (): Promise<string[]> =>
                    (
                        await cyclotron.query('SELECT id FROM cyclotron_jobs WHERE function_id = $1', [hogFlow.id])
                    ).rows.map((row) => row.id)
                const unkeyedFingerprint = (): string =>
                    requestFingerprint([hogFlow.id, keyed.to, keyed.distinct_id, keyed.variables])
                const claimFingerprint = async (id: string): Promise<string | undefined> =>
                    (await cyclotron.query('SELECT fingerprint FROM cyclotron_idempotency_keys WHERE id = $1', [id]))
                        .rows[0]?.fingerprint

                beforeEach(async () => {
                    await useRealQueue()
                })

                afterEach(async () => {
                    api['transactionalEmail']['batchResolverProducer'] = null
                    await cyclotron.query('DELETE FROM cyclotron_jobs WHERE function_id = $1', [hogFlow.id])
                })

                it('claims a keyed send in the cyclotron database under an id derived from the key', async () => {
                    const sent = await sendKeyed()

                    expect(sent.status).toEqual(202)
                    expect(sent.body.invocation_id).toEqual(
                        keyedRunId(team.id, 'transactional-email', keyed.idempotency_key as string)
                    )
                    expect(uuidVersion(sent.body.invocation_id)).toEqual(5)
                    expect(await jobsOfFlow()).toEqual([sent.body.invocation_id])
                    expect(await claimFingerprint(sent.body.invocation_id)).toEqual(
                        new EncryptedFields(hub.CDP_SEALED_STATE_KEYS).sign(FINGERPRINT_PURPOSE, unkeyedFingerprint())
                    )
                    const published = encodedRuns
                        .filter((run) => run.runId === sent.body.invocation_id)
                        .flatMap((run) => parseJSON(run.message.value.toString()).alsoMatches)
                    expect(published).toContain(await claimFingerprint(sent.body.invocation_id))
                    expect(published).not.toContain(unkeyedFingerprint())
                    const shared = new EncryptedFields(hub.ENCRYPTION_SALT_KEYS).signatures(
                        FINGERPRINT_PURPOSE,
                        unkeyedFingerprint()
                    )
                    expect(published.filter((signature: string) => shared.includes(signature))).toEqual([])
                })

                it.each([
                    ['a signature under the shared keys it was signed with before the sealed state keys', () => {}],
                    [
                        'a keyed signature under a key that has since rotated',
                        () => {
                            api['transactionalEmail']['fingerprintSigner'] = new EncryptedFields(
                                `11beef0011beef0011beef0011beef11,${hub.ENCRYPTION_SALT_KEYS}`
                            )
                        },
                    ],
                ])('replays a retry whose claim holds %s', async (_, rotateKeys) => {
                    const fingerprintSigner = api['transactionalEmail']['fingerprintSigner']
                    try {
                        const sent = await sendKeyed()
                        await cyclotron.query('UPDATE cyclotron_idempotency_keys SET fingerprint = $2 WHERE id = $1', [
                            sent.body.invocation_id,
                            new EncryptedFields(hub.ENCRYPTION_SALT_KEYS).sign(
                                FINGERPRINT_PURPOSE,
                                unkeyedFingerprint()
                            ),
                        ])
                        rotateKeys()

                        const retry = await sendKeyed()

                        expect(retry.status).toEqual(202)
                        expect(retry.body).toEqual({ ...sent.body, replayed: true })
                        expect(await jobsOfFlow()).toEqual([sent.body.invocation_id])
                    } finally {
                        api['transactionalEmail']['fingerprintSigner'] = fingerprintSigner
                    }
                })

                it.each([
                    [
                        'its recipient is now suppressed',
                        () =>
                            jest
                                .spyOn(api['transactionalEmail']['emailSuppressionService'], 'isKnownSuppressed')
                                .mockResolvedValue(true),
                    ],
                    [
                        'its workflow is gone',
                        () =>
                            jest
                                .spyOn(api['hogFlowManager'], 'getHogFlowCheckingPrimaryOnMiss')
                                .mockResolvedValue(null),
                    ],
                ])('replays a retry from the cyclotron database when %s', async (_, refuse) => {
                    const sent = await sendKeyed()
                    refuse()

                    const retry = await sendKeyed()

                    expect(retry.status).toEqual(202)
                    expect(retry.body).toEqual({ ...sent.body, replayed: true })
                    expect(await jobsOfFlow()).toEqual([sent.body.invocation_id])
                })

                it('replays a scheduled send from the cyclotron database with the time it was scheduled for', async () => {
                    const scheduledAt = inDays(2)
                    const sent = await sendKeyedOn('transactional_email', { ...body, scheduled_at: scheduledAt })

                    const retry = await sendKeyedOn('transactional_email', { ...body, scheduled_at: scheduledAt })

                    expect(sent.body).toMatchObject({ status: 'scheduled', scheduled_at: scheduledAt })
                    expect(retry.status).toEqual(202)
                    expect(retry.body).toEqual({ ...sent.body, replayed: true })
                    expect(await jobsOfFlow()).toEqual([sent.body.invocation_id])
                })

                it.each([
                    ['refuses', inDays(30.01), 400],
                    ['schedules', inDays(29.9), 202],
                ])('%s a keyed send scheduled that far after it was accepted', async (_, scheduledAt, status) => {
                    const res = await sendKeyedOn('transactional_email', { ...body, scheduled_at: scheduledAt })

                    expect(res.status).toEqual(status)
                })

                it('rejects a reused key', async () => {
                    const sent = await sendKeyed()

                    const res = await sendKeyed({ ...keyed, to: 'someone-else@example.com' })

                    expect(res.status).toEqual(422)
                    expect(res.body).toEqual({ error: 'idempotency_key_reused' })
                    expect(await jobsOfFlow()).toEqual([sent.body.invocation_id])
                })

                it('queues one job for two first requests with the same key', async () => {
                    const responses = await Promise.all([sendKeyed(), sendKeyed()])

                    const jobs = await jobsOfFlow()
                    expect(jobs).toHaveLength(1)
                    // A request that looks up the key after the other's insert answers replayed, so either may.
                    expect(responses.map((res) => [res.status, res.body.invocation_id])).toEqual([
                        [202, jobs[0]],
                        [202, jobs[0]],
                    ])
                    expect(responses.map((res) => res.body.replayed)).toContain(false)
                    expect(responses.map((res) => typeof res.body.replayed)).toEqual(['boolean', 'boolean'])
                })
            })
        })

        describe('with a scheduled_at', () => {
            beforeEach(async () => {
                await useRealQueue()
            })

            const sendAt = (route: 'transactional_email' | 'transactional_email/send', scheduledAt: string) =>
                sendOn(
                    route,
                    hogFlow.id,
                    { Authorization: `Bearer ${tokenFor(route, team.id, hogFlow.id)}` },
                    {
                        ...(route === 'transactional_email' ? body : { ...body, send: codeSend }),
                        scheduled_at: scheduledAt,
                    }
                )

            it.each(['transactional_email', 'transactional_email/send'] as const)(
                'parks a send on %s until its time on the fast lane',
                async (route) => {
                    const scheduledAt = new Date(Date.now() + 30 * DAY_MS).toISOString()

                    const res = await sendAt(route, scheduledAt)

                    expect(res.status).toEqual(202)
                    expect(res.body).toEqual({
                        status: 'scheduled',
                        invocation_id: expect.any(String),
                        scheduled_at: scheduledAt,
                        replayed: false,
                        attachment_count: 0,
                        attachment_bytes: 0,
                    })
                    const job = await storedJob(res.body.invocation_id)
                    expect(new Date(job.scheduled).toISOString()).toEqual(scheduledAt)
                    expect(job.priority).toEqual(0)
                    const { state } = parseJSON(job.state.toString())
                    expect(state).toMatchObject({ scheduledAt })
                    expect(await idsAnEmailWorkerClaims()).toEqual([])
                    expect(emailStatusRows()).toEqual([
                        expect.objectContaining({
                            message_id: res.body.invocation_id,
                            status: 'scheduled',
                            recipient: body.to,
                            function_id: hogFlow.id,
                            scheduled_at: toClickHouseTime(new Date(scheduledAt)),
                            status_at: toClickHouseTime(new Date(state.statusAt)),
                        }),
                    ])
                }
            )

            it.each([
                ['another scheduled time', inDays(2), inDays(3)],
                ['a scheduled time added', undefined, inDays(2)],
            ])('rejects the key for a retry with %s and keeps only the first job', async (_desc, first, retry) => {
                const idempotency_key = `key-${new UUIDT().toString()}`
                const sendKeyedAt = (scheduledAt: string | undefined) =>
                    sendOn(
                        'transactional_email/send',
                        hogFlow.id,
                        { Authorization: `Bearer ${tokenFor('transactional_email/send', team.id, hogFlow.id)}` },
                        { ...body, send: codeSend, idempotency_key, ...(scheduledAt && { scheduled_at: scheduledAt }) }
                    )
                const accepted = await sendKeyedAt(first)

                const res = await sendKeyedAt(retry)

                expect(res.status).toEqual(422)
                expect(res.body).toEqual({ error: 'idempotency_key_reused' })
                const emailJobs = await cyclotron.query(`SELECT id FROM cyclotron_jobs WHERE queue_name = 'email'`)
                expect(emailJobs.rows.map((row) => row.id)).toEqual([accepted.body.invocation_id])
            })

            it('sends at once when the time has passed', async () => {
                const res = await sendAt('transactional_email', new Date(Date.now() - 60_000).toISOString())

                expect(res.status).toEqual(202)
                expect(res.body).toMatchObject({ status: 'queued', scheduled_at: null })
                expect(await idsAnEmailWorkerClaims()).toEqual([res.body.invocation_id])
                expect(emailStatusRows()).toEqual([expect.objectContaining({ status: 'queued' })])
            })

            it.each([
                ['more than 30 days ahead', inDays(30.01), 'invalid_scheduled_at'],
                ['without an offset', '2026-12-01T09:00:00', 'invalid_request'],
                ['that is not a time', 'tomorrow', 'invalid_request'],
            ])('refuses a time %s and queues nothing', async (_desc, scheduledAt, outcome) => {
                const before = await outcomeCount(outcome)

                const res = await sendAt('transactional_email/send', scheduledAt)

                expect(res.status).toEqual(400)
                expect(await outcomeCount(outcome)).toEqual(before + 1)
                if (outcome === 'invalid_scheduled_at') {
                    expect(res.body).toEqual({ error: 'invalid_scheduled_at', reason: 'too_far' })
                }
                expect(
                    (await cyclotron.query(`SELECT 1 FROM cyclotron_jobs WHERE queue_name = 'email'`)).rowCount
                ).toEqual(0)
                expect(emailStatusRows()).toEqual([])
            })
        })

        describe('through the cyclotron queue', () => {
            const queuedSends = async (flowId: string): Promise<unknown[]> => {
                const { rows } = await cyclotron.query(
                    'SELECT id, team_id, state FROM cyclotron_jobs WHERE function_id = $1',
                    [flowId]
                )
                const opener = new EncryptedFields(hub.CDP_SEALED_STATE_KEYS)
                return rows.map(
                    (row) => decodeJobState({ id: row.id, teamId: row.team_id, state: row.state }, opener).state?.send
                )
            }

            beforeEach(async () => {
                await useRealQueue()
            })

            it.each([
                ['a code send with rendered content', codeSend],
                [
                    'a code send with html that has no text to derive',
                    { ...codeSend, content: { subject: 'Hi', html: '<img src="https://example.com/a.png" alt="Hi">' } },
                ],
                ['a code send for a local template', { tracking: { captureEngagement: false } }],
                [
                    'a code send without open tracking',
                    { ...codeSend, tracking: { captureEngagement: true, opens: false } },
                ],
                [
                    'a code send with click tracking',
                    { ...codeSend, tracking: { captureEngagement: true, clicks: true } },
                ],
                [
                    'a code send without click tracking',
                    { ...codeSend, tracking: { captureEngagement: true, clicks: false } },
                ],
                ['a code send marked sensitive', { ...codeSend, sensitive: true }],
                ['a code send marked not sensitive', { ...codeSend, sensitive: false }],
                [
                    'a code send with copies to addresses that use atext symbols',
                    { ...codeSend, cc: ['jane=tag@example.com'], bcc: ['jane~tag@example.com'] },
                ],
            ])('stamps %s on the queued run', async (_desc, acceptedSend) => {
                const res = await sendAccepted(hogFlow.id, { ...body, send: acceptedSend })

                expect(res.status).toEqual(202)
                expect(await queuedSends(hogFlow.id)).toEqual([acceptedSend])
            })

            it.each([
                ['a field this version does not know', { ...codeSend, priority: 'high' }],
                [
                    'a content field this version does not know',
                    { ...codeSend, content: { ...codeSend.content, amp: '<p/>' } },
                ],
                [
                    'a sender field this version does not know',
                    { ...codeSend, from: { ...codeSend.from, replyName: 'Ops' } },
                ],
                [
                    'a tracking field this version does not know',
                    { ...codeSend, tracking: { captureEngagement: true, pixel: false } },
                ],
                [
                    'click tracking without open tracking',
                    { ...codeSend, tracking: { captureEngagement: true, opens: false, clicks: true } },
                ],
                ['a sensitivity that is not a boolean', { ...codeSend, sensitive: 'yes' }],
                ['content without a body', { ...codeSend, content: { subject: 'Hi', html: '', text: '' } }],
                ['content with an empty subject', { ...codeSend, content: { subject: '', text: 'Hi' } }],
                ['a sender without an integration', { ...codeSend, from: { email: 'security@example.com' } }],
                ['no tracking choice', { content: codeSend.content }],
                [
                    'more than 10 cc addresses',
                    { ...codeSend, cc: Array.from({ length: 11 }, (_, i) => `copy-${i}@example.com`) },
                ],
                ['a header PostHog sets itself', { ...codeSend, headers: { 'X-PostHog-Tracking-Code': 'forged' } }],
                ['a header outside the list', { ...codeSend, headers: { Sender: 'someone@example.com' } }],
                ['a header too long for SES once encoded', { ...codeSend, headers: { 'X-Note': 'é'.repeat(101) } }],
                ['a tag SES would refuse', { ...codeSend, tags: { plan: 'pro plan' } }],
                ['a List-Id with non-ASCII text', { ...codeSend, headers: { 'List-Id': 'Café <news.example.com>' } }],
                ['a header value with a line break', { ...codeSend, headers: { 'X-Note': 'a\r\nBcc: b@example.com' } }],
                ['a message category', { ...codeSend, category: { id: 'news', type: 'marketing' } }],
            ])('refuses a code send with %s', async (_desc, acceptedSend) => {
                const invalidBefore = await outcomeCount('invalid_request')

                const res = await sendAccepted(hogFlow.id, { ...body, send: acceptedSend })

                expect(res.status).toEqual(400)
                expect(await outcomeCount('invalid_request')).toEqual(invalidBefore + 1)
                expect(await queuedSends(hogFlow.id)).toEqual([])
            })

            it.each([
                ['headers', 'off the caller fields allowlist', '', 400, []],
                ['headers', 'on the caller fields allowlist', '*', 202, [{ 'X-Entity-Ref-ID': 'order-1' }]],
                ['tags', 'off the caller fields allowlist', '', 400, []],
                ['tags', 'on the caller fields allowlist', '*', 202, [{ plan: 'pro' }]],
            ])('answers a code send with %s from a team %s', async (field, _desc, teams, status, queued) => {
                const allowlist = api['transactionalEmail']['callerEmailFieldsTeams']
                api['transactionalEmail']['callerEmailFieldsTeams'] = buildIntegerMatcher(teams, true)
                try {
                    const value = field === 'headers' ? { 'X-Entity-Ref-ID': 'order-1' } : { plan: 'pro' }
                    const send = { ...codeSend, [field]: value }

                    const res = await sendAccepted(hogFlow.id, { ...body, send })

                    expect(res.status).toEqual(status)
                    if (status === 400) {
                        expect(parseJSON(res.body.error)).toEqual([
                            { code: 'unrecognized_keys', path: ['send'], keys: [field] },
                        ])
                    }
                    const sends = (await queuedSends(hogFlow.id)) as Record<string, unknown>[]
                    expect(sends.map((queuedSend) => queuedSend[field])).toEqual(queued)
                } finally {
                    api['transactionalEmail']['callerEmailFieldsTeams'] = allowlist
                }
            })
        })

        it('queues a template send without an accepted send, even when the request carries one', async () => {
            const res = await send(
                hogFlow.id,
                { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` },
                { ...body, send: codeSend }
            )

            expect(res.status).toEqual(202)
            const [invocation] = mockQueueInvocations.mock.calls[0][0]
            expect(invocation.state.send).toBeUndefined()
        })

        it('refuses a send on the accepted send route without the send', async () => {
            const invalidBefore = await outcomeCount('invalid_request')

            const res = await sendAccepted(hogFlow.id, body)

            expect(res.status).toEqual(400)
            expect(await outcomeCount('invalid_request')).toEqual(invalidBefore + 1)
            expect(mockQueueInvocations).not.toHaveBeenCalled()
        })

        it.each([
            [
                'a bcc address is suppressed',
                'recipient_suppressed',
                { bcc: ['hidden@example.com'] },
                () =>
                    jest
                        .spyOn(api['transactionalEmail']['emailSuppressionService'], 'isSuppressed')
                        .mockImplementation((_teamId, email) => Promise.resolve(email === 'hidden@example.com')),
            ],
            [
                "a cc address's domain has no mail servers",
                'recipient_unreachable',
                { cc: ['copy@example.com'] },
                () =>
                    jest
                        .spyOn(api['transactionalEmail']['emailValidationService'], 'getRecipientSkipReason')
                        .mockImplementation((_teamId, email) =>
                            Promise.resolve(email === 'copy@example.com' ? 'Skipping send: no mail servers.' : null)
                        ),
            ],
            ['a cc address is malformed', 'recipient_unreachable', { cc: ['copy@ph\u3002example.com'] }, () => {}],
        ] as const)('refuses the whole code send when %s', async (_desc, code, copies, refuse) => {
            refuse()

            const res = await sendAccepted(hogFlow.id, { ...body, send: { ...codeSend, ...copies } })

            expect(res.status).toEqual(422)
            expect(res.body).toEqual({ error: code })
            expect(mockQueueInvocations).not.toHaveBeenCalled()
        })

        describe('queued on Cyclotron Postgres', () => {
            let cyclotron: Pool
            let posthogDb: PostgresProxy
            let personsDb: PostgresProxy
            let bucket: BucketProxy
            let router: PostgresRouter
            let queueName: string
            let filesApi: CdpApi
            let filesApp: express.Application
            let filesServer: Server
            let invoice: StoredFile
            let receipt: StoredFile
            let large: StoredFile

            const notReadHere = (): Promise<never> =>
                Promise.reject(new Error('These tests look persons up by distinct id only'))
            const personsReadFrom = (postgres: PostgresRouter): PersonReadRepository => ({
                fetchPerson: (teamId, distinctId) => fetchPostgresPersonByDistinctId(postgres, teamId, distinctId),
                fetchPersonsByDistinctIds: async (teamPersons) => {
                    const found = await Promise.all(
                        teamPersons.map(async ({ teamId, distinctId }) => {
                            const person = await fetchPostgresPersonByDistinctId(postgres, teamId, distinctId)
                            return person ? [{ ...person, distinct_id: distinctId }] : []
                        })
                    )
                    return found.flat()
                },
                fetchPersonsByPersonIds: notReadHere,
                fetchDistinctIdsForPersons: notReadHere,
            })
            const apisOfOneTest: { cdpApi: CdpApi; server: Server }[] = []
            const buildFilesApi = async (settings: Partial<Hub> = {}): Promise<CdpApi> => {
                const producer = new EmailQueueOfOneTest(queueName, hub)
                await producer.startAsProducer()
                return new CdpApi(
                    {
                        ...hub,
                        CDP_EMAIL_ATTACHMENTS_TEAMS: `${team.id}`,
                        CDP_EMAIL_ATTACHMENTS_S3_ENDPOINT: bucket.endpoint,
                        CDP_EMAIL_ATTACHMENTS_S3_PREFIX: attachmentStoreConfig.CDP_EMAIL_ATTACHMENTS_S3_PREFIX,
                        ...settings,
                    },
                    {
                        ...cdpDeps,
                        postgres: router,
                        personRepository: personsReadFrom(router),
                        emailAttachmentsValkey: createEmailAttachmentsValkeyPool(hub),
                    },
                    { hogQueue: createMockJobQueue(), hogflowQueue: producer }
                )
            }
            const servedForOneTest = async (settings: Partial<Hub>): Promise<express.Application> => {
                const cdpApi = await buildFilesApi(settings)
                const served = serve(cdpApi)
                apisOfOneTest.push({ cdpApi, server: served.listen(0, () => {}) })
                return served
            }
            const serve = (cdpApi: CdpApi): express.Application => {
                const served = setupExpressApp()
                served.use('/', cdpApi.router())
                return served
            }

            type QueuedJob = { id: string; status: string; send: Record<string, unknown>; stored: string }
            const queuedJobs = async (): Promise<QueuedJob[]> => {
                const { rows } = await cyclotron.query(
                    'SELECT id, team_id, status, state FROM cyclotron_jobs WHERE queue_name = $1 ORDER BY created',
                    [queueName]
                )
                const opener = new EncryptedFields(hub.CDP_SEALED_STATE_KEYS)
                return rows.map((row) => ({
                    id: row.id,
                    status: row.status,
                    send: decodeJobState({ id: row.id, teamId: row.team_id, state: row.state }, opener).state?.send,
                    stored: row.state.toString('latin1'),
                }))
            }
            const queuedIds = async (): Promise<string[]> => (await queuedJobs()).map((job) => job.id)

            const reference = (file: StoredFile) => ({
                sha256: file.metadata.sha256,
                filename: 'invoice.pdf',
                content_type: 'application/pdf',
            })
            const newKey = () => `key-${new UUIDT().toString()}`
            type SendOptions = {
                acceptedSend?: object
                flowId?: string
                variables?: Record<string, string>
                distinctId?: string
                to?: string
                app?: express.Application
            }
            const sendOnFilesApi = (
                payload: Record<string, unknown>,
                { flowId = hogFlow.id, app: served = filesApp }: SendOptions = {}
            ) =>
                supertest(served)
                    .post(`/api/projects/${team.id}/hog_flows/${flowId}/transactional_email/send`)
                    .set({ Authorization: `Bearer ${tokenFor('transactional_email/send', team.id, flowId)}` })
                    .send(payload)
            const sendWithFiles = (
                key: string,
                attachments: object[],
                {
                    acceptedSend = codeSend as object,
                    variables = body.variables as Record<string, string>,
                    distinctId = body.distinct_id,
                    to = body.to,
                    ...options
                }: SendOptions = {}
            ) =>
                sendOnFilesApi(
                    {
                        ...body,
                        to,
                        distinct_id: distinctId,
                        variables,
                        idempotency_key: key,
                        send: { ...acceptedSend, attachments },
                    },
                    options
                )

            beforeAll(async () => {
                cyclotron = new Pool({ connectionString: hub.CYCLOTRON_NODE_DATABASE_URL })
                posthogDb = await PostgresProxy.start(new URL(hub.DATABASE_URL))
                personsDb = await PostgresProxy.start(new URL(hub.PERSONS_DATABASE_URL || hub.DATABASE_URL))
                bucket = await BucketProxy.start()
                router = new PostgresRouter({
                    ...hub,
                    DATABASE_URL: posthogDb.url,
                    DATABASE_READONLY_URL: posthogDb.url,
                    PERSONS_DATABASE_URL: personsDb.url,
                    PERSONS_READONLY_DATABASE_URL: personsDb.url,
                })
                queueName = `transactional-email-test-${randomUUID()}`
                filesApi = await buildFilesApi()
                filesApp = serve(filesApi)
                filesServer = filesApp.listen(0, () => {})
                invoice = await uploadAttachment(team.id, { filename: 'invoice.pdf' })
                receipt = await uploadAttachment(team.id, { filename: 'receipt.pdf' })
                large = await uploadAttachment(team.id, { filename: 'large.pdf' }, Buffer.alloc(28_800_000, 'a'))
            })

            beforeEach(async () => {
                await insertHogFunctionTemplate(hub.postgres, emailTemplate)
            })

            afterEach(async () => {
                posthogDb.releaseAll()
                personsDb.releaseAll()
                bucket.lastModifiedAgeMs = 0
                bucket.release('pass')
                await Promise.all(
                    apisOfOneTest.splice(0).map(({ cdpApi, server: served }) => {
                        served.close()
                        return cdpApi.stop()
                    })
                )
                await cyclotron.query('DELETE FROM cyclotron_jobs WHERE queue_name = $1', [queueName])
            })

            afterAll(async () => {
                filesServer.close()
                await filesApi.stop()
                await Promise.all([bucket.close(), posthogDb.close(), personsDb.close()])
                await router.end()
                await cyclotron.end()
            })

            const withFile = (fields: Record<string, unknown>) => ({
                ...codeSend,
                attachments: [{ ...reference(invoice), ...fields }],
            })
            const filenameOf = (length: number) => `${'x'.repeat(length - '.pdf'.length)}.pdf`
            const contentTypeOf = (length: number) => `application/${'x'.repeat(length - 'application/'.length)}`
            const contentIdOf = (length: number) => 'x'.repeat(length)
            const filenameReason = `filename can be at most ${ATTACHMENT_FILENAME_MAX_LENGTH} characters`
            const contentTypeReason = `content_type needs 1 to ${ATTACHMENT_CONTENT_TYPE_MAX_LENGTH} characters`
            const contentIdReason = `content_id needs 1 to ${ATTACHMENT_CONTENT_ID_MAX_LENGTH} characters`

            it.each<[string, () => object, () => object, string]>([
                [
                    'a field this version does not know',
                    () => ({ ...codeSend, priority: 'high' }),
                    () => codeSend,
                    '"priority"',
                ],
                [
                    'a content field this version does not know',
                    () => ({ ...codeSend, content: { ...codeSend.content, amp: '<p/>' } }),
                    () => codeSend,
                    '"amp"',
                ],
                [
                    'a sender field this version does not know',
                    () => ({ ...codeSend, from: { ...codeSend.from, replyName: 'Ops' } }),
                    () => codeSend,
                    '"replyName"',
                ],
                [
                    'a tracking field this version does not know',
                    () => ({ ...codeSend, tracking: { captureEngagement: true, pixel: false } }),
                    () => codeSend,
                    '"pixel"',
                ],
                [
                    'content without a body',
                    () => ({ ...codeSend, content: { subject: 'Hi', html: '', text: '' } }),
                    () => codeSend,
                    'content needs html or text',
                ],
                [
                    'content with an empty subject',
                    () => ({ ...codeSend, content: { subject: '', text: 'Hi' } }),
                    () => codeSend,
                    '"subject"',
                ],
                [
                    'a sender without an integration',
                    () => ({ ...codeSend, from: { email: 'security@example.com' } }),
                    () => codeSend,
                    '"integrationId"',
                ],
                ['no tracking choice', () => ({ content: codeSend.content }), () => codeSend, '"tracking"'],
                [
                    'more than 10 cc addresses',
                    () => ({ ...codeSend, cc: Array.from({ length: 11 }, (_, i) => `copy-${i}@example.com`) }),
                    () => codeSend,
                    '"cc"',
                ],
                [
                    'more than 10 files',
                    () => ({ ...codeSend, attachments: Array(11).fill(reference(invoice)) }),
                    () => codeSend,
                    '"attachments"',
                ],
                [
                    'a file hash that is not 64 lowercase hex characters',
                    () => withFile({ sha256: invoice.metadata.sha256.toUpperCase() }),
                    () => codeSend,
                    '"sha256"',
                ],
                ['a file without a name', () => withFile({ filename: '' }), () => codeSend, '"filename"'],
                [
                    'a reply thread whose parent is not a Message-ID',
                    () => ({ ...codeSend, thread: { inReplyTo: '<parent>', references: [] } }),
                    () => ({ ...codeSend, thread: { inReplyTo: '<parent@example.com>', references: [] } }),
                    '"inReplyTo"',
                ],
                [
                    'a reply thread with more than 100 references',
                    () => ({
                        ...codeSend,
                        thread: {
                            inReplyTo: '<parent@example.com>',
                            references: Array.from({ length: 101 }, (_, i) => `<m${i}@example.com>`),
                        },
                    }),
                    () => ({
                        ...codeSend,
                        thread: {
                            inReplyTo: '<parent@example.com>',
                            references: Array.from({ length: 100 }, (_, i) => `<m${i}@example.com>`),
                        },
                    }),
                    '"references"',
                ],
                [
                    'a file field this version does not know',
                    () => withFile({ disposition: 'inline' }),
                    () => codeSend,
                    '"disposition"',
                ],
                [
                    'an inline file instead of a reference',
                    () => ({
                        ...codeSend,
                        attachments: [
                            { filename: 'report.pdf', content: 'c2VjcmV0LWZpbGU=', contentType: 'application/pdf' },
                        ],
                    }),
                    () => codeSend,
                    '"sha256"',
                ],
                [
                    'a file name over the SES limit',
                    () => withFile({ filename: filenameOf(ATTACHMENT_FILENAME_MAX_LENGTH + 1) }),
                    () => withFile({ filename: filenameOf(ATTACHMENT_FILENAME_MAX_LENGTH) }),
                    filenameReason,
                ],
                [
                    'a content type over the SES limit',
                    () => withFile({ content_type: contentTypeOf(ATTACHMENT_CONTENT_TYPE_MAX_LENGTH + 1) }),
                    () => withFile({ content_type: contentTypeOf(ATTACHMENT_CONTENT_TYPE_MAX_LENGTH) }),
                    contentTypeReason,
                ],
                ['an empty content type', () => withFile({ content_type: '' }), () => withFile({}), contentTypeReason],
                [
                    'a content id over the SES limit',
                    () => withFile({ content_id: contentIdOf(ATTACHMENT_CONTENT_ID_MAX_LENGTH + 1) }),
                    () => withFile({ content_id: contentIdOf(ATTACHMENT_CONTENT_ID_MAX_LENGTH) }),
                    contentIdReason,
                ],
                ['an empty content id', () => withFile({ content_id: '' }), () => withFile({}), contentIdReason],
                [
                    'a file name that starts a new header line',
                    () => withFile({ filename: 'invoice.pdf\r\nBcc: someone@example.com' }),
                    () => withFile({ filename: 'invoice.pdf' }),
                    'filename cannot contain control characters',
                ],
                [
                    'a content type that starts a new header line',
                    () => withFile({ content_type: 'application/pdf\r\nBcc: someone@example.com' }),
                    () => withFile({}),
                    'content_type cannot contain control characters',
                ],
                [
                    'a content id with a control character',
                    () => withFile({ content_id: 'logo\n' }),
                    () => withFile({}),
                    'content_id cannot contain control characters',
                ],
                [
                    'a file type SES does not send',
                    () => withFile({ filename: 'setup.exe' }),
                    () => withFile({ filename: 'setup.exe.pdf' }),
                    'SES does not send .exe files, so setup.exe cannot be attached',
                ],
                [
                    'a file type SES does not send, in upper case',
                    () => withFile({ filename: 'Invoice.PDF.JS' }),
                    () => withFile({ filename: 'Invoice.PDF.JSON' }),
                    'SES does not send .js files, so Invoice.PDF.JS cannot be attached',
                ],
            ])(
                'refuses a code send with %s, naming it, queues nothing, and its key sends once it is fixed',
                async (_desc, refused, fixed, reason) => {
                    const invalidBefore = await outcomeCount('invalid_request')
                    const idempotency_key = newKey()

                    const res = await sendOnFilesApi({ ...body, idempotency_key, send: refused() })
                    const queuedOnRefusal = await queuedIds()
                    const retried = await sendOnFilesApi({ ...body, idempotency_key, send: fixed() })

                    expect(res.status).toEqual(400)
                    expect(res.body.error).toContain(reason)
                    expect(await outcomeCount('invalid_request')).toEqual(invalidBefore + 1)
                    expect(queuedOnRefusal).toEqual([])
                    expect(retried.status).toEqual(202)
                    expect(await queuedIds()).toEqual([retried.body.invocation_id])
                }
            )

            it('queues the references of the files it verified, without their bytes, answers their totals, and the worker delivers those files', async () => {
                const recipient = `${randomUUID()}@example.com`
                await insertIntegration(hub.postgres, team.id, {
                    id: codeSend.from.integrationId,
                    kind: 'email',
                    config: {
                        email: codeSend.from.email,
                        name: codeSend.from.name,
                        domain: 'example.com',
                        verified: true,
                        provider: 'ses',
                    },
                })
                const logo = {
                    sha256: receipt.metadata.sha256,
                    filename: 'logo.png',
                    content_type: 'image/png',
                    content_id: 'logo',
                }

                const generated = await flowThrough(
                    { exit },
                    [step('trigger', 'email'), step('email', 'exit')],
                    'transactional',
                    {
                        email: {
                            templating: 'liquid',
                            value: {
                                to: { email: '{{ event.properties.to | raw }}', name: '' },
                                cc: '',
                                bcc: '',
                                from: { integrationId: null },
                                replyTo: '',
                                subject: '',
                                preheader: '',
                                text: '',
                                html: '',
                            },
                        },
                    }
                )

                const res = await sendWithFiles(newKey(), [reference(invoice), logo], {
                    to: recipient,
                    flowId: generated.id,
                })

                expect(res.status).toBe(202)
                expect(res.body).toEqual({
                    status: 'queued',
                    invocation_id: expect.any(String),
                    scheduled_at: null,
                    replayed: false,
                    attachment_count: 2,
                    attachment_bytes: invoice.bytes.length + receipt.bytes.length,
                })
                const [job] = await queuedJobs()
                expect(job.id).toBe(res.body.invocation_id)
                expect(job.send).toEqual({
                    ...codeSend,
                    attachments: [
                        {
                            sha256: invoice.metadata.sha256,
                            filename: 'invoice.pdf',
                            contentType: 'application/pdf',
                            sizeBytes: invoice.bytes.length,
                        },
                        {
                            sha256: receipt.metadata.sha256,
                            filename: 'logo.png',
                            contentType: 'image/png',
                            contentId: 'logo',
                            sizeBytes: receipt.bytes.length,
                        },
                    ],
                })
                for (const file of [invoice, receipt]) {
                    expect(job.stored).not.toContain(file.bytes.toString('latin1'))
                    expect(job.stored).not.toContain(file.bytes.toString('base64'))
                }

                const ses = await startFakeSes({
                    [hub.SES_TRACKED_CONFIGURATION_SET]: { tracking: true },
                    [hub.SES_UNTRACKED_CONFIGURATION_SET]: { tracking: false },
                })
                const workerConfig = {
                    ...hub,
                    CDP_CYCLOTRON_BATCH_DELAY_MS: 10,
                    CDP_EMAIL_ATTACHMENTS_S3_PREFIX: attachmentStoreConfig.CDP_EMAIL_ATTACHMENTS_S3_PREFIX,
                }
                const worker = new CdpCyclotronWorkerEmail(
                    workerConfig,
                    createCdpConsumerDeps(hub),
                    new EmailQueueOfOneTest(queueName, workerConfig),
                    new InFlightRegistry({ budgetBytes: 2 ** 40, heapLimitBytes: 2 ** 40, maxInFlight: 1 }, () => 0)
                )
                worker.emailService.sesTransport = sesTransportFor(ses)
                await worker.start()
                try {
                    const delivered = await waitForExpect(() => {
                        expect(deliveredTo(ses, recipient)).toHaveLength(1)
                        return deliveredTo(ses, recipient)[0]
                    })
                    expect(delivered.attachments).toEqual([
                        {
                            filename: 'invoice.pdf',
                            contentType: 'application/pdf',
                            contentId: undefined,
                            inline: false,
                            bytes: invoice.bytes,
                        },
                        {
                            filename: 'logo.png',
                            contentType: 'image/png',
                            contentId: 'logo',
                            inline: true,
                            bytes: receipt.bytes,
                        },
                    ])
                } finally {
                    await worker.stop()
                    await ses.close()
                }
            })

            it.each([
                ['goes out now', undefined],
                ['is scheduled', inDays(1)],
            ])(
                'keeps the files of a send that %s until the last day a reschedule can move it to',
                async (_desc, scheduledAt) => {
                    const file = await uploadAttachment(team.id, {})
                    bucket.lastModifiedAgeMs = ATTACHMENT_LIFETIME_MS - 20 * DAY_MS

                    const res = await sendOnFilesApi({
                        ...body,
                        idempotency_key: newKey(),
                        send: { ...codeSend, attachments: [reference(file)] },
                        ...(scheduledAt && { scheduled_at: scheduledAt }),
                    })

                    expect(res.status).toBe(202)
                    expect(bucket.copied.filter((path) => path.endsWith(`/${file.metadata.sha256}`))).toHaveLength(1)
                }
            )

            it.each([
                ['the same files', () => [reference(invoice)], 202],
                ['other files', () => [reference(receipt)], 422],
            ])(
                'answers a retry of a keyed send with files that names %s from its first send, and queues one job',
                async (_name, retryFiles, status) => {
                    const key = newKey()
                    const sent = await sendWithFiles(key, [reference(invoice)])

                    const retried = await sendWithFiles(key, retryFiles())

                    expect(sent.status).toBe(202)
                    expect(retried.status).toBe(status)
                    expect(retried.body).toEqual(
                        status === 202 ? { ...sent.body, replayed: true } : { error: 'idempotency_key_reused' }
                    )
                    expect(await queuedIds()).toEqual([sent.body.invocation_id])
                }
            )

            const flowThrough = async (
                steps: SimpleHogFlowRepresentation['actions'],
                edges: SimpleHogFlowRepresentation['edges'],
                category: 'transactional' | 'marketing' = 'transactional',
                emailInputs: Record<string, CyclotronInputType> = {},
                emailConfig: { skip_frequency_cap?: boolean } = {}
            ): Promise<HogFlow> =>
                await insertHogFlow(
                    new FixtureHogFlowBuilder()
                        .withTeamId(team.id)
                        .withStatus('active')
                        .withExitCondition('exit_only_at_end')
                        .withWorkflow({
                            actions: {
                                trigger: { type: 'trigger', config: { type: 'api' } },
                                ...steps,
                                email: {
                                    type: 'function_email',
                                    config: {
                                        template_id: 'template-email',
                                        inputs: emailInputs,
                                        message_category_type: category,
                                        ...emailConfig,
                                    },
                                },
                            },
                            edges,
                        })
                        .build()
                )
            const delay = { type: 'delay', config: { delay_duration: '1h' } } as const
            const exit = { type: 'exit', config: {} } as const
            const step = (from: string, to: string) => ({ from, to, type: 'continue' as const })

            const shapesThatCannotCarryFiles: [string, () => Promise<HogFlow>, string][] = [
                [
                    'a delay before its email step',
                    () => flowThrough({ delay }, [step('trigger', 'delay'), step('delay', 'email')]),
                    'workflow_shape_not_supported',
                ],
                [
                    'an email step the frequency cap can hold',
                    () => flowThrough({}, [step('trigger', 'email')], 'marketing'),
                    'workflow_can_wait',
                ],
                [
                    'a marketing email step that skips the frequency cap, which the team sending cap can still hold',
                    () => flowThrough({}, [step('trigger', 'email')], 'marketing', {}, { skip_frequency_cap: true }),
                    'workflow_can_wait',
                ],
            ]

            it.each(shapesThatCannotCarryFiles)(
                'refuses a send with files to a workflow with %s, queues nothing, and releases the key',
                async (_name, arrange, code) => {
                    const flow = await arrange()
                    const key = newKey()
                    const stagesBefore = await stageCounts()

                    const res = await sendWithFiles(key, [reference(invoice)], { flowId: flow.id })
                    const stagesOfTheRefusal = stageCountChanges(stagesBefore, await stageCounts())
                    const queuedOnRefusal = await queuedIds()
                    const retry = await sendWithFiles(key, [reference(invoice)])

                    expect(res.status).toBe(400)
                    expect(res.body).toEqual({
                        error: code,
                        reason: expect.any(String),
                        fix: expect.any(String),
                    })
                    expect(stagesOfTheRefusal).toEqual({
                        auth: 1,
                        validate: 1,
                        load: 1,
                        build: 1,
                        idempotency: 1,
                        total: 1,
                    })
                    expect(queuedOnRefusal).toEqual([])
                    expect(retry.status).toBe(202)
                    expect(retry.body).toMatchObject({ replayed: false })
                    expect(await queuedIds()).toEqual([retry.body.invocation_id])
                }
            )

            it.each(shapesThatCannotCarryFiles)(
                'replays a keyed send with files after its workflow changed to %s',
                async (_name, arrange) => {
                    const flow = await flowThrough({ exit }, [step('trigger', 'email'), step('email', 'exit')])
                    const key = newKey()
                    const first = await sendWithFiles(key, [reference(invoice)], { flowId: flow.id })
                    expect(first.status).toBe(202)
                    const changed = await arrange()
                    await hub.postgres.query(
                        PostgresUse.COMMON_WRITE,
                        `UPDATE posthog_hogflow SET actions = changed.actions, edges = changed.edges
                         FROM posthog_hogflow changed WHERE posthog_hogflow.id = $1 AND changed.id = $2`,
                        [flow.id, changed.id],
                        'change-workflow-shape'
                    )
                    filesApi['hogFlowManager']['onHogFlowsReloaded'](team.id, [flow.id])

                    const retry = await sendWithFiles(key, [reference(invoice)], { flowId: flow.id })

                    expect(retry.status).toBe(202)
                    expect(retry.body).toEqual({ ...first.body, replayed: true })
                    expect(await queuedIds()).toEqual([first.body.invocation_id])
                }
            )

            it('refuses files from a team off the allowlist before it claims the key, and queues nothing', async () => {
                const offTheList = await servedForOneTest({ CDP_EMAIL_ATTACHMENTS_TEAMS: `${team.id + 1}` })
                const stagesBefore = await stageCounts()

                const key = newKey()

                const res = await sendWithFiles(key, [reference(invoice)], { app: offTheList })

                expect(res.status).toBe(400)
                expect(res.body).toEqual({ error: 'field_not_accepted' })
                expect(stageCountChanges(stagesBefore, await stageCounts())).toEqual({
                    auth: 1,
                    validate: 1,
                    idempotency: 1,
                    total: 1,
                })
                expect(await queuedIds()).toEqual([])
            })

            it.each<[string, () => Promise<{ file: StoredFile; fix: () => Promise<unknown> }>]>([
                [
                    'a file that was never uploaded',
                    () => {
                        const file = attachmentFile()
                        return Promise.resolve({ file, fix: () => uploadAttachment(team.id, {}, file.bytes) })
                    },
                ],
                [
                    'a file only another team uploaded',
                    async () => {
                        const file = await uploadAttachment(await createTeam(hub.postgres, team.organization_id), {})
                        return { file, fix: () => uploadAttachment(team.id, {}, file.bytes) }
                    },
                ],
            ])(
                'refuses a send with %s, queues nothing, and its key sends once that is fixed',
                async (_name, arrange) => {
                    const { file, fix } = await arrange()
                    const key = newKey()

                    const refused = await sendWithFiles(key, [reference(file)])
                    const queuedOnRefusal = await queuedIds()
                    await fix()
                    const retried = await sendWithFiles(key, [reference(file)])

                    expect(refused.status).toBe(400)
                    expect(refused.body).toEqual({ error: 'attachment_not_uploaded', sha256: file.metadata.sha256 })
                    expect(queuedOnRefusal).toEqual([])
                    expect(retried.status).toBe(202)
                    expect(await queuedIds()).toEqual([retried.body.invocation_id])
                }
            )

            const storedEmail = (email: Record<string, string>): Record<string, CyclotronInputType> => ({
                email: {
                    templating: 'liquid',
                    value: {
                        to: { email: '{{ event.properties.to }}', name: '' },
                        from: {},
                        subject: 'Your report',
                        text: 'Your report is attached',
                        ...email,
                    },
                },
            })
            const storedTemplateRendering = async (
                email: Record<string, string>,
                chunk: string
            ): Promise<SendOptions> => {
                const flow = await insertHogFlow(
                    transactionalFlow('api', 'active', 'transactional', storedEmail(email))
                )
                return {
                    flowId: flow.id,
                    variables: { chunk },
                    acceptedSend: { tracking: { captureEngagement: false } },
                }
            }
            const storedTemplateOnAFreshApi = async (): Promise<HeldSend> => ({
                options: await storedTemplateRendering({ html: '<p>{{ variables.chunk }}</p>' }, 'x'),
                app: await servedForOneTest({}),
            })
            const aPersonWithTheDistinctId = async (): Promise<string> => {
                const distinctId = `person-${randomUUID()}`
                const person = await insertRow(hub.postgres, 'posthog_person', {
                    created_at: new Date().toISOString(),
                    properties: {},
                    team_id: team.id,
                    is_identified: true,
                    uuid: new UUIDT().toString(),
                    version: 0,
                })
                await insertRow(hub.postgres, 'posthog_persondistinctid', {
                    distinct_id: distinctId,
                    person_id: person.id,
                    team_id: team.id,
                    version: 0,
                })
                return distinctId
            }

            type HeldSend = { options?: SendOptions; app?: express.Application; fix?: () => void }
            const caught = async (query: Promise<HeldQuery>, expire: () => void): Promise<HeldQuery> => {
                const held = await query
                expire()
                return held
            }
            const realAbortSignalTimeout = AbortSignal.timeout.bind(AbortSignal)
            let verificationDeadline = new AbortController()
            const expireTheVerificationDeadline = (): void =>
                verificationDeadline.abort(new DOMException('The verification deadline passed', 'TimeoutError'))
            const queriesFor = (value: string) => (request: string) => request.includes(value)

            it.each<[string, () => Promise<HeldSend>]>([
                [
                    'no attachment store',
                    async () => ({ app: await servedForOneTest({ CDP_EMAIL_ATTACHMENTS_S3_BUCKET: '' }) }),
                ],
                [
                    'an attachment store that does not answer',
                    () => {
                        bucket.answer = 'refuse'
                        return Promise.resolve({ fix: () => bucket.release('pass') })
                    },
                ],
                [
                    'an attachment store whose HEAD outlasts the deadline, on a file that needs keeping',
                    () => {
                        bucket.answer = 'hold'
                        bucket.lastModifiedAgeMs = ATTACHMENT_LIFETIME_MS - SEND_NEEDS_FILES_FOR_MS + DAY_MS
                        void waitForExpect(() => expect(bucket.heldRequests).toBe(1)).then(
                            expireTheVerificationDeadline
                        )
                        return Promise.resolve({ fix: () => bucket.release('pass') })
                    },
                ],
                [
                    'an attachment store whose COPY outlasts the deadline, on a file that needs keeping',
                    () => {
                        bucket.answer = 'holdCopies'
                        bucket.lastModifiedAgeMs = ATTACHMENT_LIFETIME_MS - SEND_NEEDS_FILES_FOR_MS + DAY_MS
                        void waitForExpect(() => expect(bucket.heldRequests).toBe(1)).then(
                            expireTheVerificationDeadline
                        )
                        return Promise.resolve({ fix: () => bucket.release('pass') })
                    },
                ],
                [
                    'the recipient checks before the files use up the deadline',
                    async () => {
                        const to = `${randomUUID()}@example.com`
                        const lookup = posthogDb.hold(
                            (request) => request.includes('posthog_messagesuppression') && request.includes(to)
                        )
                        void lookup.then((held) => {
                            expireTheVerificationDeadline()
                            held.release()
                        })
                        return Promise.resolve({ options: { to } })
                    },
                ],
                [
                    'the template lookup of the email step fails',
                    async () => {
                        void posthogDb.hold(queriesFor('posthog_hogfunctiontemplate')).then((held) => held.drop())
                        return await storedTemplateOnAFreshApi()
                    },
                ],
                [
                    'the template lookup of the email step outlasts the deadline',
                    async () => {
                        void caught(
                            posthogDb.hold(queriesFor('posthog_hogfunctiontemplate')),
                            expireTheVerificationDeadline
                        )
                        return await storedTemplateOnAFreshApi()
                    },
                ],
                [
                    'the person lookup fails',
                    async () => {
                        const distinctId = await aPersonWithTheDistinctId()
                        void personsDb.hold(queriesFor(distinctId)).then((held) => held.drop())
                        return { options: { distinctId } }
                    },
                ],
                [
                    'the person lookup outlasts the deadline',
                    async () => {
                        const distinctId = await aPersonWithTheDistinctId()
                        void caught(personsDb.hold(queriesFor(distinctId)), expireTheVerificationDeadline)
                        return { options: { distinctId } }
                    },
                ],
                [
                    'the custom UTM tags of the email step render past the deadline',
                    async () => {
                        const distinctId = await aPersonWithTheDistinctId()
                        const flow = transactionalFlow('api', 'active', 'transactional', storedEmail({ html: 'x' }))
                        const emailStep = flow.actions.find((action) => action.type === 'function_email')!
                        const slowUtmTag = renderThatOutlastsTheLiquidLimit
                        Object.assign(emailStep.config, {
                            utm_tags_enabled: true,
                            utm_params: {
                                utm_source: slowUtmTag,
                                utm_medium: slowUtmTag,
                                utm_campaign: slowUtmTag,
                                utm_content: slowUtmTag,
                            },
                        })
                        const { id: flowId } = await insertHogFlow(flow)
                        const realNow = performance.now.bind(performance)
                        let skippedMs = 0
                        const clock = jest.spyOn(performance, 'now').mockImplementation(() => realNow() + skippedMs)
                        void personsDb.hold(queriesFor(distinctId)).then((held) => {
                            skippedMs = ATTACHMENT_VERIFICATION_DEADLINE_MS - 2 * LIQUID_RENDER_LIMIT_MS
                            held.release()
                        })
                        return {
                            options: {
                                flowId,
                                distinctId,
                                acceptedSend: { tracking: { captureEngagement: false } },
                            },
                            fix: () => clock.mockRestore(),
                        }
                    },
                ],
            ])(
                'answers 503 when %s without waiting on held work, queues nothing, asks the store for nothing after the answer, and its key sends once that is fixed',
                async (_name, arrange) => {
                    const deadlines = jest.spyOn(AbortSignal, 'timeout').mockImplementation((ms: number) => {
                        if (ms !== ATTACHMENT_VERIFICATION_DEADLINE_MS) {
                            return realAbortSignalTimeout(ms)
                        }
                        verificationDeadline = new AbortController()
                        return verificationDeadline.signal
                    })
                    const { options, app: refusingApp, fix } = await arrange()
                    const key = newKey()

                    const refused = await sendWithFiles(key, [reference(invoice)], { ...options, app: refusingApp })
                    const bucketRequestsAtTheAnswer = bucket.requests
                    posthogDb.releaseAll()
                    personsDb.releaseAll()
                    fix?.()
                    await waitForExpect(() => expect(bucket.heldRequests).toBe(0))
                    const queuedBeforeTheRetry = await queuedIds()
                    const bucketRequestsBeforeTheRetry = bucket.requests
                    deadlines.mockRestore()
                    const retried = await sendWithFiles(key, [reference(invoice)], options)

                    expect(refused.status).toBe(503)
                    expect(refused.body).toEqual({ error: 'delivery_unavailable' })
                    expect(queuedBeforeTheRetry).toEqual([])
                    expect(bucketRequestsBeforeTheRetry).toBe(bucketRequestsAtTheAnswer)
                    expect(retried.status).toBe(202)
                    expect(await queuedIds()).toEqual([retried.body.invocation_id])
                }
            )

            const roomForBodies = MESSAGE_MAX_BYTES - estimateMessageBytes([28_800_000])
            const bodyThatOverflows = 'x'.repeat(roomForBodies)
            const chunkThatFitsOnceNotTwice = 'x'.repeat(Math.ceil(roomForBodies / 2))
            const link = '<a href="https://example.com/">x</a>'
            const linksThatFitUntilTracked = link.repeat(Math.floor((roomForBodies * 0.7) / link.length))
            const contentOf = (html: string): SendOptions => ({
                acceptedSend: { ...codeSend, content: { subject: 'Your report', html } },
            })
            const chunkRenderedTwice = { html: '<p>{{ variables.chunk }}</p><p>{{ variables.chunk }}</p>' }
            const chunkAsPreheader = { html: '<p>Your report</p>', preheader: '{{ variables.chunk }}' }
            const renderThatOutlastsTheLiquidLimit =
                '{% for a in (1..1000) %}{% for b in (1..1000) %}{% for c in (1..1000) %}x{% endfor %}{% endfor %}{% endfor %}'
            const chunkRenderedTwiceBehindAnUnclosedTag = { html: `{% if variables.chunk %}${chunkRenderedTwice.html}` }

            it.each<[string, () => Promise<SendOptions>]>([
                ['content', () => Promise.resolve(contentOf('x'))],
                ['a stored template whose rendered body', () => storedTemplateRendering(chunkRenderedTwice, 'x')],
                [
                    'a stored template that fails to parse at accept, counted as no body, whose body',
                    () => storedTemplateRendering(chunkRenderedTwiceBehindAnUnclosedTag, chunkThatFitsOnceNotTwice),
                ],
                [
                    'content on the generated workflow, a trigger, an email step and an exit, whose body',
                    async () => ({
                        ...contentOf('x'),
                        flowId: (await flowThrough({ exit }, [step('trigger', 'email'), step('email', 'exit')])).id,
                    }),
                ],
            ])('accepts a send with files and %s fits beside them, and queues it', async (_name, arrange) => {
                const res = await sendWithFiles(newKey(), [reference(large)], await arrange())

                expect(res.status).toBe(202)
                expect(res.body).toMatchObject({ attachment_count: 1, attachment_bytes: large.bytes.length })
                expect(await queuedIds()).toEqual([res.body.invocation_id])
            })

            it.each<[string, () => Promise<SendOptions>]>([
                ['content', () => Promise.resolve(contentOf(bodyThatOverflows))],
                [
                    'content whose links grow once the worker tracks them',
                    () => Promise.resolve(contentOf(linksThatFitUntilTracked)),
                ],
                [
                    'a stored template that renders a chunk twice',
                    () => storedTemplateRendering(chunkRenderedTwice, chunkThatFitsOnceNotTwice),
                ],
                [
                    'a stored template whose preheader goes into the html',
                    () => storedTemplateRendering(chunkAsPreheader, bodyThatOverflows),
                ],
                [
                    'a stored template whose body grows with the person it sends to',
                    async () => ({
                        ...(await storedTemplateRendering(
                            { html: '<p>Your report</p>{% if person.id %}{{ variables.chunk }}{% endif %}' },
                            bodyThatOverflows
                        )),
                        distinctId: await aPersonWithTheDistinctId(),
                    }),
                ],
                [
                    'a stored template whose body renders only once the worker supplies its groups',
                    () =>
                        storedTemplateRendering(
                            { html: '<p>Your report</p>{% if groups %}{{ variables.chunk }}{% endif %}' },
                            bodyThatOverflows
                        ),
                ],
                [
                    'content whose subject',
                    () =>
                        Promise.resolve({
                            acceptedSend: {
                                ...codeSend,
                                content: { subject: bodyThatOverflows, html: '<p>Your report</p>' },
                            },
                        }),
                ],
                [
                    'a stored template whose rendered subject',
                    () => storedTemplateRendering({ subject: '{{ variables.chunk }}' }, bodyThatOverflows),
                ],
            ])(
                'refuses a send with files and %s too large to fit beside them, queues nothing, and its key sends smaller files',
                async (_name, arrange) => {
                    const options = await arrange()
                    const key = newKey()

                    const res = await sendWithFiles(key, [reference(large)], options)
                    const queuedOnRefusal = await queuedIds()
                    const retried = await sendWithFiles(key, [reference(invoice)], options)

                    expect(res.status).toBe(400)
                    expect(res.body).toEqual({
                        error: 'message_too_large',
                        message_bytes: expect.any(Number),
                        max_message_bytes: MESSAGE_MAX_BYTES,
                        attachment_bytes: large.bytes.length,
                    })
                    expect(res.body.message_bytes).toBeGreaterThan(MESSAGE_MAX_BYTES)
                    expect(queuedOnRefusal).toEqual([])
                    expect(retried.status).toBe(202)
                    expect(await queuedIds()).toEqual([retried.body.invocation_id])
                }
            )

            it('answers 503, not a template refusal, when the text of a text-only email step renders into the deadline, and queues nothing', async () => {
                const distinctId = await aPersonWithTheDistinctId()
                const { id: flowId } = await insertHogFlow(
                    transactionalFlow(
                        'api',
                        'active',
                        'transactional',
                        storedEmail({ text: renderThatOutlastsTheLiquidLimit })
                    )
                )
                const realNow = performance.now.bind(performance)
                let skippedMs = 0
                const clock = jest.spyOn(performance, 'now').mockImplementation(() => realNow() + skippedMs)
                void personsDb.hold(queriesFor(distinctId)).then((held) => {
                    skippedMs = ATTACHMENT_VERIFICATION_DEADLINE_MS - LIQUID_RENDER_LIMIT_MS / 2
                    held.release()
                })
                try {
                    const res = await sendWithFiles(newKey(), [reference(invoice)], {
                        flowId,
                        distinctId,
                        acceptedSend: { tracking: { captureEngagement: false } },
                    })

                    expect(res.status).toBe(503)
                    expect(res.body).toEqual({ error: 'delivery_unavailable' })
                    expect(await queuedIds()).toEqual([])
                } finally {
                    clock.mockRestore()
                }
            })

            it('queues a send with files whose email step fails to render at accept, and logs none of its variables', async () => {
                const secret = `reset-token-${randomUUID()}`
                const options = await storedTemplateRendering({ html: '{% include variables.chunk %}' }, secret)
                const emitted = emittedLogLines()

                let res: supertest.Response
                try {
                    res = await sendWithFiles(newKey(), [reference(invoice)], options)
                } finally {
                    emitted.stop()
                }

                expect(res.status).toBe(202)
                expect(await queuedIds()).toEqual([res.body.invocation_id])
                expect(
                    emitted.lines.some((line) =>
                        String(parseJSON(line).msg).endsWith('Could not render the email step of a send with files')
                    )
                ).toBe(true)
                expect(emitted.lines.join('')).not.toContain(secret)
            })

            const storedUtmValue = async (utmCampaign: string): Promise<SendOptions> => {
                const flow = transactionalFlow('api', 'active', 'transactional', storedEmail({ html: '<p>x</p>' }))
                const emailStep = flow.actions.find((action) => action.type === 'function_email')!
                Object.assign(emailStep.config, { utm_tags_enabled: true, utm_params: { utm_campaign: utmCampaign } })
                const { id: flowId } = await insertHogFlow(flow)
                return { flowId, acceptedSend: { tracking: { captureEngagement: false } } }
            }

            it.each<[string, string, () => Promise<SendOptions>]>([
                [
                    'goes over a template limit',
                    'email_render_limit_exceeded',
                    () => storedTemplateRendering({ html: renderThatOutlastsTheLiquidLimit }, 'x'),
                ],
                [
                    'has a body whose HTML and text together hold one Liquid tag over the limit',
                    'email_body_too_many_tags',
                    () =>
                        storedTemplateRendering(
                            {
                                html: '{{ variables.chunk }}'.repeat(EMAIL_BODY_TAG_LIMIT / 2 + 1),
                                text: '{% if variables.chunk %}x{% endif %}'.repeat(EMAIL_BODY_TAG_LIMIT / 4),
                            },
                            'x'
                        ),
                ],
                [
                    'has a body whose one Liquid block brings it one tag over the limit',
                    'email_body_too_many_tags',
                    () =>
                        storedTemplateRendering(
                            { html: `{% liquid\n${'echo variables.chunk\n'.repeat(EMAIL_BODY_TAG_LIMIT)}%}` },
                            'x'
                        ),
                ],
                [
                    'has a body whose quoted Liquid block opener comes before the Liquid tags over the limit',
                    'email_body_too_many_tags',
                    () =>
                        storedTemplateRendering(
                            { html: `{{ '{% liquid ' }}${'{{ variables.chunk }}'.repeat(EMAIL_BODY_TAG_LIMIT)}` },
                            'x'
                        ),
                ],
                [
                    'has a body whose one Liquid block, opened with an encoded space, brings it one tag over the limit',
                    'email_body_too_many_tags',
                    () =>
                        storedTemplateRendering(
                            { html: `{% liquid%20\n${'echo variables.chunk\n'.repeat(EMAIL_BODY_TAG_LIMIT)}%}` },
                            'x'
                        ),
                ],
                [
                    'has a body whose one Liquid block, opened after a blank only Liquid reads as blank, brings it one tag over the limit',
                    'email_body_too_many_tags',
                    () =>
                        storedTemplateRendering(
                            { html: `{%\u180Eliquid\n${'echo variables.chunk\n'.repeat(EMAIL_BODY_TAG_LIMIT)}%}` },
                            'x'
                        ),
                ],
                [
                    'has a body full of Liquid tags, which would take seconds to parse',
                    'email_body_too_many_tags',
                    () => storedTemplateRendering({ html: '{{ x }}'.repeat(100_000) }, 'x'),
                ],
                [
                    'has a subject full of Liquid tags, which would take seconds to parse',
                    'email_body_too_many_tags',
                    () => storedTemplateRendering({ subject: '{{ x }}'.repeat(100_000) }, 'x'),
                ],
                [
                    'has a UTM value one character over the length limit',
                    'utm_value_too_long',
                    () => storedUtmValue('x'.repeat(UTM_VALUE_LIMIT_CHARS + 1)),
                ],
                [
                    'has a UTM value full of Liquid tags, which would take seconds to parse',
                    'utm_value_too_long',
                    () => storedUtmValue('{{ x }}'.repeat(100_000)),
                ],
            ])(
                'refuses a send with files whose email step %s, queues nothing, and frees its key',
                async (_name, error, arrange) => {
                    const options = await arrange()
                    const key = newKey()

                    const refused = await sendWithFiles(key, [reference(invoice)], options)
                    const retried = await sendWithFiles(key, [reference(invoice)], options)

                    expect(refused.status).toBe(400)
                    expect(refused.body).toEqual({
                        error,
                        reason: expect.stringContaining('"function_email"'),
                        fix: expect.any(String),
                    })
                    expect(retried.body.error).toBe(error)
                    expect(await queuedIds()).toEqual([])
                }
            )

            it('accepts a send with files whose email editor design state holds more Liquid tags than the step may render', async () => {
                const inputs = storedEmail({ html: '<p>{{ variables.chunk }}</p>' })
                inputs.email.value.design = { body: '{{ variables.chunk }}'.repeat(EMAIL_BODY_TAG_LIMIT + 1) }
                const { id: flowId } = await insertHogFlow(transactionalFlow('api', 'active', 'transactional', inputs))

                const res = await sendWithFiles(newKey(), [reference(invoice)], {
                    flowId,
                    variables: { chunk: 'x' },
                    acceptedSend: { tracking: { captureEngagement: false } },
                })

                expect(res.status).toBe(202)
                expect(await queuedIds()).toEqual([res.body.invocation_id])
            })

            it('accepts a send without files whose email step body holds more Liquid tags than a send with files may', async () => {
                const options = await storedTemplateRendering(
                    { html: '{{ variables.chunk }}'.repeat(EMAIL_BODY_TAG_LIMIT + 1) },
                    'x'
                )

                const res = await sendWithFiles(newKey(), [], options)

                expect(res.status).toBe(202)
                expect(await queuedIds()).toEqual([res.body.invocation_id])
            })
        })

        it.each<[string, () => { payload: Record<string, unknown>; verify?: () => void }]>([
            [
                'the team is over its email quota',
                () => {
                    jest.spyOn(api['deps'].quotaLimiting, 'isTeamQuotaLimited').mockResolvedValue(true)
                    return { payload: body }
                },
            ],
            [
                "the lookup of the recipient's mail servers fails",
                () => {
                    jest.spyOn(
                        api['transactionalEmail']['emailValidationService'],
                        'getRecipientSkipReason'
                    ).mockRestore()
                    const resolveMx = jest.mocked(
                        api['transactionalEmail']['emailValidationService']['resolver'].resolveMx
                    )
                    resolveMx.mockRejectedValueOnce(Object.assign(new Error('queryMx ETIMEOUT'), { code: 'ETIMEOUT' }))
                    // A domain no other test sends to, so no cached verdict answers before the lookup.
                    const domain = `${new UUIDT().toString()}.example.org`
                    return {
                        payload: { ...body, to: `user@${domain}` },
                        verify: () => expect(resolveMx).toHaveBeenCalledWith(domain),
                    }
                },
            ],
        ])('queues a send when %s', async (_desc, arrange) => {
            const { payload, verify } = arrange()
            const queuedBefore = await outcomeCount('queued')

            const res = await send(hogFlow.id, { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` }, payload)

            expect(res.status).toEqual(202)
            verify?.()
            expect(await outcomeCount('queued')).toEqual(queuedBefore + 1)
            expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
        })

        it('queues the send for the email worker to hold when the suppression list cannot be read', async () => {
            jest.spyOn(api['transactionalEmail']['emailSuppressionService'], 'isSuppressed').mockRejectedValueOnce(
                new SuppressionLookupError()
            )

            const res = await send(hogFlow.id, { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` })

            expect(res.status).toEqual(202)
            expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
        })

        it('refuses a send of a marketing email when the team is over its email quota', async () => {
            jest.spyOn(api['deps'].quotaLimiting, 'isTeamQuotaLimited').mockResolvedValue(true)
            const marketingFlow = await insertHogFlow(transactionalFlow('api', 'active', 'marketing'))
            const limitedBefore = await outcomeCount('quota_limited')

            const res = await send(marketingFlow.id, {
                Authorization: `Bearer ${mintToken(team.id, marketingFlow.id)}`,
            })

            expect(res.status).toEqual(429)
            expect(await outcomeCount('quota_limited')).toEqual(limitedBefore + 1)
            expect(mockQueueInvocations).not.toHaveBeenCalled()
        })

        describe.each([
            ['a template send', 'transactional_email', {}],
            ['a code send', 'transactional_email/send', { send: codeSend }],
        ])('for %s', (_kind, route, extra) => {
            it.each([
                [
                    'email sending is suspended for the project',
                    'sending_suspended',
                    () =>
                        jest
                            .spyOn(api['transactionalEmail']['teamWorkflowsConfigService'], 'getEmailSendingSuspension')
                            .mockResolvedValueOnce('staff'),
                ],
                [
                    "the transactional email's sending is paused",
                    'sending_paused',
                    () =>
                        jest
                            .spyOn(api['hogFlowManager'], 'getHogFlowCheckingPrimaryOnMiss')
                            .mockResolvedValueOnce({ ...hogFlow, email_sending_paused_at: Date.now() }),
                ],
                [
                    'the recipient is suppressed',
                    'recipient_suppressed',
                    () =>
                        jest
                            .spyOn(api['transactionalEmail']['emailSuppressionService'], 'isSuppressed')
                            .mockResolvedValueOnce(true),
                ],
                [
                    "the recipient's domain has no mail servers",
                    'recipient_unreachable',
                    () =>
                        jest
                            .spyOn(api['transactionalEmail']['emailValidationService'], 'getRecipientSkipReason')
                            .mockResolvedValueOnce('Skipping send: the domain has no reachable mail servers.'),
                ],
            ] as const)('refuses a send the email worker would skip because %s', async (_desc, code, refuse) => {
                refuse()
                const refusedBefore = await outcomeCount(code)
                const stagesBefore = await stageCounts()
                const keyed = { ...body, ...extra, idempotency_key: `key-${new UUIDT().toString()}` }
                const headers = { Authorization: `Bearer ${tokenFor(route, team.id, hogFlow.id)}` }

                const refused = await sendOn(route, hogFlow.id, headers, keyed)

                expect(refused.status).toEqual(422)
                expect(refused.body).toEqual({ error: code })
                expect(await outcomeCount(code)).toEqual(refusedBefore + 1)
                // The reserve and the release of the key count once, as one idempotency observation.
                expect(stageCountChanges(stagesBefore, await stageCounts())).toEqual({
                    auth: 1,
                    validate: 1,
                    load: 1,
                    build: 1,
                    idempotency: 1,
                    checks: 1,
                    total: 1,
                })
                expect(mockQueueInvocations).not.toHaveBeenCalled()
                const refusedSend = {
                    team_id: team.id,
                    message_id: expect.any(String),
                    recipient: 'user@example.com',
                    function_id: hogFlow.id,
                }
                expect(emailStatusRows()).toEqual([
                    expect.objectContaining({ ...refusedSend, status: 'failed', reason: code }),
                    expect.objectContaining({ ...refusedSend, status: 'queued', reason: '' }),
                ])
                const [failedRow, queuedRow] = emailStatusRows()
                expect(failedRow.message_id).toEqual(queuedRow.message_id)

                const retry = await sendOn(route, hogFlow.id, headers, keyed)

                expect(retry.status).toEqual(202)
                expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
            })

            it('replays a keyed send whose workflow stopped being active since it went out', async () => {
                const keyed = { ...body, ...extra, idempotency_key: `key-${new UUIDT().toString()}` }
                const headers = { Authorization: `Bearer ${tokenFor(route, team.id, hogFlow.id)}` }
                const first = await sendOn(route, hogFlow.id, headers, keyed)
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `UPDATE posthog_hogflow SET status = 'draft' WHERE id = $1`,
                    [hogFlow.id],
                    'deactivate-workflow'
                )
                api['hogFlowManager']['onHogFlowsReloaded'](team.id, [hogFlow.id])

                const retry = await sendOn(route, hogFlow.id, headers, keyed)

                expect(retry.status).toEqual(202)
                expect(retry.body).toEqual({ ...first.body, replayed: true })
                expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
            })
        })

        it.each([
            ['a valid address', { to: 'user@example.com' }, 202, 'queued'],
            ...[
                'jane=tag@example.com',
                'jane~tag@example.com',
                'jane#tag@example.com',
                "o'brien@example.com",
                'a!b$c%d&e*f/g?h^i`j|k~l@example.com',
                'jane@sub.example.co.uk',
            ].map((to) => [to, { to }, 202, 'queued'] as const),
            ...[
                'jane@bücher.example',
                'jane@[192.0.2.1]',
                '"jane doe"@example.com',
                'jane@localhost',
                '.jane@example.com',
                'jane.@example.com',
                'jane..doe@example.com',
            ].map((to) => [to, { to }, 422, 'recipient_unreachable'] as const),
            ['a domain with a fullwidth dot', { to: 'user@ph\uFF0Eexample.com' }, 422, 'recipient_unreachable'],
            ['an ideographic full stop', { to: 'user@ph\u3002example.com' }, 422, 'recipient_unreachable'],
            ['a zero-width space', { to: 'user\u200B@example.com' }, 422, 'recipient_unreachable'],
            ['no recipient', { to: undefined }, 400, 'invalid_request'],
            [
                'a bad address and no distinct_id',
                { to: 'user@ph\u3002example.com', distinct_id: '' },
                400,
                'invalid_request',
            ],
        ] as const)('answers a send to %s', async (_desc, overrides, expectedStatus, outcome) => {
            const warn = jest.spyOn(logger, 'warn')
            const before = await outcomeCount(outcome)

            const res = await send(
                hogFlow.id,
                { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` },
                { ...body, ...overrides }
            )

            expect(res.status).toEqual(expectedStatus)
            expect(await outcomeCount(outcome)).toEqual(before + 1)
            expect(mockQueueInvocations).toHaveBeenCalledTimes(expectedStatus === 202 ? 1 : 0)
            if (expectedStatus === 422) {
                expect(res.body).toEqual({ error: 'recipient_unreachable' })
            }
            const validationLogs = warn.mock.calls.filter((args) =>
                args.includes('Transactional email request failed validation')
            )
            expect(validationLogs).toHaveLength(expectedStatus === 400 ? 1 : 0)
            expect(JSON.stringify(validationLogs)).not.toContain('example.com')
        })

        it.each([
            [
                'sending_suspended',
                422,
                [
                    'sending_suspended',
                    'sending_paused',
                    'recipient_suppressed',
                    'quota_limited',
                    'recipient_unreachable',
                ],
            ],
            [
                'sending_paused',
                422,
                ['sending_paused', 'recipient_suppressed', 'quota_limited', 'recipient_unreachable'],
            ],
            ['recipient_suppressed', 422, ['recipient_suppressed', 'quota_limited', 'recipient_unreachable']],
            ['quota_limited', 429, ['quota_limited', 'recipient_unreachable']],
        ] as const)('refuses with %s when it and every later check would refuse', async (code, status, reasons) => {
            // Marketing, because a transactional email bypasses the quota.
            const marketingFlow = await insertHogFlow(transactionalFlow('api', 'active', 'marketing'))
            const arrange: Record<(typeof reasons)[number], () => void> = {
                sending_suspended: () =>
                    jest
                        .spyOn(api['transactionalEmail']['teamWorkflowsConfigService'], 'getEmailSendingSuspension')
                        .mockResolvedValue('staff'),
                sending_paused: () =>
                    jest
                        .spyOn(api['hogFlowManager'], 'getHogFlowCheckingPrimaryOnMiss')
                        .mockResolvedValue({ ...marketingFlow, email_sending_paused_at: Date.now() }),
                recipient_suppressed: () =>
                    jest
                        .spyOn(api['transactionalEmail']['emailSuppressionService'], 'isSuppressed')
                        .mockResolvedValue(true),
                quota_limited: () =>
                    jest.spyOn(api['deps'].quotaLimiting, 'isTeamQuotaLimited').mockResolvedValue(true),
                recipient_unreachable: () =>
                    jest
                        .spyOn(api['transactionalEmail']['emailValidationService'], 'getRecipientSkipReason')
                        .mockResolvedValue('Skipping send: the domain has no reachable mail servers.'),
            }
            reasons.forEach((reason) => arrange[reason]())

            const res = await send(marketingFlow.id, {
                Authorization: `Bearer ${mintToken(team.id, marketingFlow.id)}`,
            })

            expect(res.status).toEqual(status)
            expect(res.body).toEqual({ error: code })
            expect(mockQueueInvocations).not.toHaveBeenCalled()
        })

        it('sends to a recipient whose only suppression is a spam complaint', async () => {
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `INSERT INTO posthog_messagesuppression
                    (id, team_id, identifier, source, reason, transient_bounce_count,
                     suppressed, suppressed_at, deleted, created_at, updated_at)
                 VALUES (gen_random_uuid(), $1, $2, 'COMPLAINT', 'test row', 0,
                     true, NOW(), false, NOW(), NOW())`,
                [team.id, body.to],
                'test-insert-suppression'
            )

            const res = await send(hogFlow.id, { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` })

            expect(res.status).toEqual(202)
            expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
        })

        const withPushStep = (hogFlow: HogFlow, keepsEmail: boolean, type = 'function_push'): HogFlow => ({
            ...hogFlow,
            actions: [
                ...hogFlow.actions.filter((action) => keepsEmail || action.type !== 'function_email'),
                {
                    id: 'push',
                    name: 'push',
                    description: '',
                    type,
                    config: { template_id: 'template-native-push', inputs: {} },
                    created_at: 0,
                    updated_at: 0,
                } as any,
            ],
        })

        it.each([
            ['a workflow with another trigger', () => transactionalFlow('schedule', 'active'), []],
            ['a transactional email that is not active', () => transactionalFlow('api', 'draft'), ['failed', 'queued']],
            ['a workflow that only sends a push', () => withPushStep(transactionalFlow('api', 'active'), false), []],
            [
                'a workflow that only runs the push template from a generic function step',
                () => withPushStep(transactionalFlow('api', 'active'), false, 'function'),
                [],
            ],
        ] as const)('refuses to run %s', async (_desc, flow, loggedStatuses) => {
            const other = await insertHogFlow(flow())

            const res = await send(other.id, { Authorization: `Bearer ${mintToken(team.id, other.id)}` })

            expect(res.status).toEqual(400)
            expect(res.body).toEqual({ error: 'not_sendable' })
            expect(mockQueueInvocations).not.toHaveBeenCalled()
            expect(emailStatusRows()).toEqual(
                loggedStatuses.map((loggedStatus) =>
                    expect.objectContaining({
                        recipient: body.to,
                        function_id: other.id,
                        status: loggedStatus,
                        reason: loggedStatus === 'failed' ? 'transactional_email_paused' : '',
                    })
                )
            )
        })

        it('logs a keyed send refused by a disabled workflow apart from the send its key makes once the workflow is enabled', async () => {
            const flow = await insertHogFlow(transactionalFlow('api', 'draft'))
            const auth = { Authorization: `Bearer ${mintToken(team.id, flow.id)}` }
            const keyed = { ...body, idempotency_key: `key-${new UUIDT().toString()}` }
            const refused = await send(flow.id, auth, keyed)
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET status = 'active' WHERE id = $1`,
                [flow.id],
                'enable-workflow'
            )
            await publishHogFlowReload(flow.id)

            const accepted = await send(flow.id, auth, keyed)

            expect(refused.body).toEqual({ error: 'not_sendable' })
            expect(accepted.status).toEqual(202)
            const rows = emailStatusRows()
            const underAcceptedId = (row: Record<string, unknown>): boolean =>
                row.message_id === accepted.body.invocation_id
            expect(rows.filter(underAcceptedId).map(({ status }) => status)).toEqual(['queued'])
            expect(
                rows.filter((row) => !underAcceptedId(row)).map(({ status, reason }) => ({ status, reason }))
            ).toEqual([
                { status: 'failed', reason: 'transactional_email_paused' },
                { status: 'queued', reason: '' },
            ])
        })

        it('sends an email whose workflow also has a push step', async () => {
            const mixed = await insertHogFlow(withPushStep(transactionalFlow('api', 'active'), true))

            const res = await send(mixed.id, { Authorization: `Bearer ${mintToken(team.id, mixed.id)}` })

            expect(res.status).toEqual(202)
            expect(mockQueueInvocations).toHaveBeenCalledTimes(1)
        })

        it.each([
            ['transactional_email', body],
            ['transactional_email/send', { ...body, send: codeSend }],
        ])(
            'sends on %s under a workflow the replica does not have yet, reading the primary once',
            async (route, payload) => {
                const unseen = await _insertHogFlow(hub.postgres, transactionalFlow('api', 'active'))
                const query = hideHogFlowsFromReplica(hub.postgres, [unseen.id])
                const post = () =>
                    supertest(app)
                        .post(`/api/projects/${team.id}/hog_flows/${unseen.id}/${route}`)
                        .set({ Authorization: `Bearer ${tokenFor(route, team.id, unseen.id)}` })
                        .send(payload)

                expect((await post()).status).toEqual(202)
                expect((await post()).status).toEqual(202)

                expect(mockQueueInvocations).toHaveBeenCalledTimes(2)
                expect(
                    query.mock.calls.filter(
                        ([use, , , tag]) => use === PostgresUse.COMMON_WRITE && tag === 'fetchHogFlows'
                    )
                ).toHaveLength(1)
            }
        )

        it.each(['transactional_email', 'transactional_email/send'])(
            'authenticates every send on %s',
            async (route) => {
                const post = (headers: Record<string, string>) =>
                    supertest(app)
                        .post(`/api/projects/${team.id}/hog_flows/${hogFlow.id}/${route}`)
                        .set(headers)
                        .send({ ...body, send: codeSend })

                expect((await post({})).status).toEqual(401)
                expect(
                    (await post({ Authorization: `Bearer ${tokenFor(route, team.id + 1, hogFlow.id)}` })).status
                ).toEqual(401)
                expect(mockQueueInvocations).not.toHaveBeenCalled()
            }
        )

        it.each([
            ['a template send token on the code send route', 'transactional_email/send', 'transactional_email'],
            ['a code send token on the template send route', 'transactional_email', 'transactional_email/send'],
        ])('refuses %s', async (_desc, route, tokenRoute) => {
            const unauthorizedBefore = await outcomeCount('unauthorized')

            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${hogFlow.id}/${route}`)
                .set({ Authorization: `Bearer ${tokenFor(tokenRoute, team.id, hogFlow.id)}` })
                .send({ ...body, send: codeSend })

            expect(res.status).toEqual(401)
            expect(await outcomeCount('unauthorized')).toEqual(unauthorizedBefore + 1)
            expect(mockQueueInvocations).not.toHaveBeenCalled()
        })

        it.each([
            ['no token', () => ({})],
            [
                "another workflow's token",
                () => ({ Authorization: `Bearer ${mintToken(team.id, new UUIDT().toString())}` }),
            ],
            ["another team's token", () => ({ Authorization: `Bearer ${mintToken(team.id + 1, hogFlow.id)}` })],
            [
                'a step-resume-audience token',
                () => ({
                    Authorization: `Bearer ${mintToken(team.id, hogFlow.id, {
                        audience: 'posthog:workflows:step_resume',
                    })}`,
                }),
            ],
        ])('rejects a request with %s', async (_desc, headers) => {
            const res = await send(hogFlow.id, headers())

            expect(res.status).toEqual(401)
            expect(mockQueueInvocations).not.toHaveBeenCalled()
        })

        describe('to many recipients in one batch', () => {
            type BatchRoute = 'transactional_email/batch' | 'transactional_email/send/batch'
            const TEMPLATE: BatchRoute = 'transactional_email/batch'
            const CODE: BatchRoute = 'transactional_email/send/batch'
            const kindOf = (route: BatchRoute) => (route === CODE ? 'code_send_batch' : 'template_batch')
            const pathOf = (route: BatchRoute) => `/api/projects/${team.id}/hog_flows/${hogFlow.id}/${route}`
            // A null kind mints the single template send's token, which carries no kind.
            const authorizationFor = (kind: string | null) =>
                `Bearer ${mintToken(team.id, hogFlow.id, { claims: kind ? { kind } : {} })}`
            const sendBatchTo = (
                served: express.Application,
                route: BatchRoute,
                payload: unknown,
                kind: string | null = kindOf(route)
            ) =>
                supertest(served)
                    .post(pathOf(route))
                    .set({ Authorization: authorizationFor(kind) })
                    .send(payload as object)
            const sendBatch = (route: BatchRoute, payload: unknown, kind?: string | null) =>
                sendBatchTo(app, route, payload, kind)
            const recipient = (to: string, extra: Record<string, unknown> = {}) => ({
                to,
                distinct_id: `person-${to}`,
                idempotency_key: `key-${new UUIDT().toString()}`,
                ...extra,
            })
            const runIdOf = ({ idempotency_key }: { idempotency_key: string }) =>
                keyedRunId(team.id, 'transactional-email', idempotency_key)
            const storedRuns = async (): Promise<string[]> => {
                const { rows } = await cyclotron.query(`SELECT id FROM cyclotron_jobs WHERE queue_name = 'email'`)
                return rows.map((row) => row.id)
            }
            const intakeRunsOf = (records: Buffer[]) =>
                records.map((value) => {
                    const { kind, teamId, job } = parseJSON(value.toString())
                    return { kind, teamId, id: job.id, distinctId: job.distinctId }
                })
            const queuedAs = (invocationId: string) =>
                expect.objectContaining({ status: 'queued', replayed: false, invocation_id: invocationId })
            const refusableRecipients = async () => {
                const suppressed = recipient(`bounced-${new UUIDT().toString()}@example.com`)
                await api['transactionalEmail']['emailSuppressionService'].recordHardBounces(team.id, [suppressed.to])
                // A domain no other test sends to, so no cached verdict answers before its null MX record does.
                const noMailDomain = `${new UUIDT().toString()}.example.org`
                jest.spyOn(
                    api['transactionalEmail']['emailValidationService']['resolver'],
                    'resolveMx'
                ).mockImplementation((domain) =>
                    Promise.resolve([{ exchange: domain === noMailDomain ? '.' : 'mx.example.com', priority: 10 }])
                )
                return { suppressed, unreachable: recipient(`user@${noMailDomain}`) }
            }
            const variablesOf = (records: Buffer[]): Record<string, unknown> =>
                Object.fromEntries(
                    records.map((value) => {
                        const { job } = parseJSON(value.toString())
                        const opener = new EncryptedFields(api['config'].CDP_SEALED_STATE_KEYS)
                        const row = { id: job.id, teamId: team.id, state: Buffer.from(JSON.stringify(job.state)) }
                        const variables = decodeJobState(row, opener).state?.variables ?? {}
                        for (const variable of Object.values(variables)) {
                            const plaintext = typeof variable === 'string' ? variable : JSON.stringify(variable)
                            expect(value.toString()).not.toContain(plaintext)
                        }
                        return [job.id, variables]
                    })
                )
            let releaseStalledReads = () => {}
            const stallSuppressionReads = () => {
                const postgres = api['transactionalEmail']['emailSuppressionService']['postgres']
                const query = postgres.query.bind(postgres)
                let reachedRead!: () => void
                const reached = new Promise<void>((resolve) => (reachedRead = resolve))
                let readNext = () => {}
                const held: (() => void)[] = []
                let holding = true
                jest.spyOn(postgres, 'query').mockImplementation(((...args: Parameters<typeof query>) => {
                    if (!holding || !String(args[1]).includes('blocks_transactional')) {
                        return query(...args)
                    }
                    reachedRead()
                    readNext()
                    return new Promise((resolve, reject) => held.push(() => query(...args).then(resolve, reject)))
                }) as typeof postgres.query)
                const next = () => new Promise<void>((resolve) => (readNext = resolve))
                const release = () => {
                    holding = false
                    held.splice(0).forEach((read) => read())
                }
                releaseStalledReads = release
                // Later reads go through while the held ones stay held.
                const pass = () => (holding = false)
                return { reached, next, release, pass }
            }
            let intakeRecords: () => Buffer[]

            beforeEach(async () => {
                await useRealQueue()
                intakeRecords = kafkaRecordsOn(api['config'].CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC)
            })

            afterEach(() => {
                releaseStalledReads()
                api['transactionalEmail']['refusalDeadline'] = undefined
                // The team outlives each test, so its cached workflows config would carry a suspension into the next one.
                api['transactionalEmail']['teamWorkflowsConfigService']['lazyLoader'].markForRefresh(String(team.id))
            })

            it('publishes one intake run per sendable recipient, and answers each recipient in order with its run id', async () => {
                const { suppressed, unreachable } = await refusableRecipients()
                const recipients = [
                    recipient('ada@example.com', { variables: { name: 'Ada Lovelace' } }),
                    recipient('not-an-address'),
                    recipient('cy@example.com', { distinct_id: null }),
                    recipient('bo@example.com'),
                    suppressed,
                    unreachable,
                ]

                const res = await sendBatch(TEMPLATE, { variables: { name: 'you there' }, recipients })

                expect(res.status).toEqual(200)
                expect(res.body.results).toEqual([
                    { status: 202, body: queuedAs(runIdOf(recipients[0])) },
                    { status: 422, body: { error: 'recipient_unreachable', invocation_id: runIdOf(recipients[1]) } },
                    { status: 400, body: { error: 'invalid_recipient', invocation_id: runIdOf(recipients[2]) } },
                    { status: 202, body: queuedAs(runIdOf(recipients[3])) },
                    { status: 422, body: { error: 'recipient_suppressed', invocation_id: runIdOf(suppressed) } },
                    { status: 422, body: { error: 'recipient_unreachable', invocation_id: runIdOf(unreachable) } },
                ])
                expect(intakeRunsOf(intakeRecords())).toEqual(
                    expect.arrayContaining([
                        {
                            kind: 'transactional-email',
                            teamId: team.id,
                            id: runIdOf(recipients[0]),
                            distinctId: 'person-ada@example.com',
                        },
                        {
                            kind: 'transactional-email',
                            teamId: team.id,
                            id: runIdOf(recipients[3]),
                            distinctId: 'person-bo@example.com',
                        },
                    ])
                )
                expect(intakeRecords()).toHaveLength(2)
                expect(variablesOf(intakeRecords())).toEqual({
                    [runIdOf(recipients[0])]: { name: 'Ada Lovelace' },
                    [runIdOf(recipients[3])]: { name: 'you there' },
                })
                expect(await storedRuns()).toEqual([])
                const refusedRows = (refused: (typeof recipients)[number], reason: string) => {
                    const row = {
                        team_id: team.id,
                        message_id: runIdOf(refused),
                        recipient: refused.to,
                        function_id: hogFlow.id,
                    }
                    return [
                        expect.objectContaining({ ...row, status: 'failed', reason }),
                        expect.objectContaining({ ...row, status: 'queued' }),
                    ]
                }
                // An address the request schema refuses gets no row, as on a single send.
                expect(emailStatusRows()).toEqual(
                    expect.arrayContaining([
                        ...refusedRows(suppressed, 'recipient_suppressed'),
                        ...refusedRows(unreachable, 'recipient_unreachable'),
                    ])
                )
                expect(emailStatusRows()).toHaveLength(4)
            })

            it('refuses the recipients whose lookups answered and publishes the rest when the suppression read does not answer in time', async () => {
                const { suppressed, unreachable } = await refusableRecipients()
                const sendable = recipient(`ada-${new UUIDT().toString()}@example.com`)
                const read = stallSuppressionReads()
                const validation = api['transactionalEmail']['emailValidationService']
                const skipReason = validation.getRecipientSkipReason.bind(validation)
                let mxAnswered!: () => void
                const verdict = new Promise<void>((resolve) => (mxAnswered = resolve))
                jest.spyOn(validation, 'getRecipientSkipReason').mockImplementation(async (teamId, email) => {
                    const reason = await skipReason(teamId, email)
                    if (email === unreachable.to) {
                        mxAnswered()
                    }
                    return reason
                })
                // The time runs out once the suppression read hangs and the mail server verdict answered.
                api['transactionalEmail']['refusalDeadline'] = () =>
                    Promise.all([read.reached, verdict]).then(() => new Promise<void>((done) => setImmediate(done)))

                const res = await sendBatch(TEMPLATE, {
                    variables: body.variables,
                    recipients: [suppressed, unreachable, sendable],
                })
                read.release()

                expect(res.body.results).toEqual([
                    { status: 202, body: queuedAs(runIdOf(suppressed)) },
                    { status: 422, body: { error: 'recipient_unreachable', invocation_id: runIdOf(unreachable) } },
                    { status: 202, body: queuedAs(runIdOf(sendable)) },
                ])
                expect(
                    intakeRunsOf(intakeRecords())
                        .map(({ id }) => id)
                        .sort()
                ).toEqual([runIdOf(suppressed), runIdOf(sendable)].sort())
            })

            it('replays a recipient whose key a single send queued, suppressed since or not, and refuses one whose key it used for other data', async () => {
                const [replayed, reused, fresh, bouncedSince] = [
                    recipient('ada@example.com'),
                    recipient('bo@example.com'),
                    recipient('cy@example.com'),
                    recipient(`bounced-${new UUIDT().toString()}@example.com`),
                ]
                const singleSendOf = (to: typeof replayed, variables: Record<string, unknown>) =>
                    send(
                        hogFlow.id,
                        { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` },
                        { to: to.to, distinct_id: to.distinct_id, idempotency_key: to.idempotency_key, variables }
                    )
                const single = await singleSendOf(replayed, body.variables)
                await singleSendOf(reused, { ...body.variables, other: true })
                const singleBeforeBounce = await singleSendOf(bouncedSince, body.variables)
                await api['transactionalEmail']['emailSuppressionService'].recordHardBounces(team.id, [bouncedSince.to])
                const afterSingles = kafkaRecordsOn(api['config'].CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC)

                const res = await sendBatch(TEMPLATE, {
                    variables: body.variables,
                    recipients: [replayed, reused, fresh, bouncedSince],
                })

                expect(res.body.results).toEqual([
                    {
                        status: 202,
                        body: expect.objectContaining({ invocation_id: single.body.invocation_id, replayed: true }),
                    },
                    { status: 422, body: { error: 'idempotency_key_reused', invocation_id: runIdOf(reused) } },
                    { status: 202, body: queuedAs(runIdOf(fresh)) },
                    {
                        status: 202,
                        body: expect.objectContaining({
                            invocation_id: singleBeforeBounce.body.invocation_id,
                            replayed: true,
                        }),
                    },
                ])
                expect(intakeRunsOf(afterSingles()).map(({ id }) => id)).toEqual([runIdOf(fresh)])
            })

            it.each([
                [
                    'the workflow is disabled',
                    400,
                    'not_sendable',
                    'transactional_email_paused',
                    async () => {
                        await hub.postgres.query(
                            PostgresUse.COMMON_WRITE,
                            `UPDATE posthog_hogflow SET status = 'draft' WHERE id = $1`,
                            [hogFlow.id],
                            'disable-workflow'
                        )
                    },
                ],
                [
                    'the workflow is gone',
                    400,
                    'not_sendable',
                    null,
                    async () => {
                        await hub.postgres.query(
                            PostgresUse.COMMON_WRITE,
                            `DELETE FROM posthog_hogflow WHERE id = $1`,
                            [hogFlow.id],
                            'delete-workflow'
                        )
                    },
                ],
                [
                    'the workflow only sends a push',
                    400,
                    'not_sendable',
                    null,
                    async () => {
                        await hub.postgres.query(
                            PostgresUse.COMMON_WRITE,
                            `UPDATE posthog_hogflow SET actions = $2::jsonb WHERE id = $1`,
                            [
                                hogFlow.id,
                                JSON.stringify([
                                    {
                                        id: 'push',
                                        name: 'push',
                                        description: '',
                                        type: 'function_push',
                                        config: { template_id: 'template-native-push', inputs: {} },
                                        created_at: 0,
                                        updated_at: 0,
                                    },
                                ]),
                            ],
                            'add-push-step'
                        )
                    },
                ],
                [
                    "the workflow's sending is paused and the suspension lookup stalls",
                    422,
                    'sending_paused',
                    'sending_paused',
                    async () => {
                        await hub.postgres.query(
                            PostgresUse.COMMON_WRITE,
                            `UPDATE posthog_hogflow SET email_sending_paused_at = now() WHERE id = $1`,
                            [hogFlow.id],
                            'pause-workflow-sending'
                        )
                        const lockHolder = new Pool({ connectionString: hub.DATABASE_URL, max: 1 })
                        const client = await lockHolder.connect()
                        await client.query('BEGIN')
                        await client.query(`SET LOCAL idle_in_transaction_session_timeout = '10s'`)
                        await client.query('LOCK TABLE workflows_teamworkflowsconfig IN ACCESS EXCLUSIVE MODE')
                        api['transactionalEmail']['teamWorkflowsConfigService']['lazyLoader'].markForRefresh(
                            String(team.id)
                        )
                        return async () => {
                            await client.query('COMMIT')
                            client.release()
                            await lockHolder.end()
                        }
                    },
                ],
                [
                    'email sending is suspended for the project',
                    422,
                    'sending_suspended',
                    'sending_suspended',
                    async () => {
                        await hub.postgres.query(
                            PostgresUse.COMMON_WRITE,
                            `INSERT INTO workflows_teamworkflowsconfig
                                (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                                 email_sending_suspended_at, email_sending_suspension_reason)
                             VALUES ($1, false, 'off', now(), 'suspended by staff')
                             ON CONFLICT (team_id) DO UPDATE SET email_sending_suspended_at = now()`,
                            [team.id],
                            'suspend-email-sending'
                        )
                        await hub.pubSub.publish('reload-team-workflows-config', JSON.stringify({ teamId: team.id }))
                        await waitForExpect(async () =>
                            expect(
                                await api['transactionalEmail']['teamWorkflowsConfigService'].getEmailSendingSuspension(
                                    team.id
                                )
                            ).toEqual('staff')
                        )
                    },
                ],
            ])(
                'refuses a whole batch when %s, a recipient already queued included, and publishes none of it',
                async (_case, status, error, loggedReason, arrange) => {
                    const accepted = recipient('ada@example.com')
                    const refused = recipient('bo@example.com')
                    const single = await send(
                        hogFlow.id,
                        { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` },
                        {
                            ...body,
                            to: accepted.to,
                            distinct_id: accepted.distinct_id,
                            idempotency_key: accepted.idempotency_key,
                        }
                    )
                    expect(single.status).toEqual(202)
                    intakeRecords = kafkaRecordsOn(api['config'].CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC)
                    const release = await arrange()
                    await publishHogFlowReload(hogFlow.id)

                    const retry = await Promise.resolve(
                        sendBatch(TEMPLATE, {
                            variables: body.variables,
                            recipients: [accepted, refused],
                        })
                    ).finally(() => release?.())

                    expect(retry.status).toEqual(status)
                    expect(retry.body).toEqual({ error })
                    expect(intakeRecords()).toEqual([])
                    const acceptedId = single.body.invocation_id
                    const attemptsOf = (to: string) => {
                        const rows = emailStatusRows().filter(
                            (row) => row.recipient === to && row.message_id !== acceptedId
                        )
                        return {
                            messages: new Set(rows.map((row) => row.message_id)).size,
                            rows: rows.map(({ status, reason }) => ({ status, reason })),
                        }
                    }
                    expect([attemptsOf(accepted.to), attemptsOf(refused.to)]).toEqual(
                        [accepted, refused].map(() =>
                            loggedReason
                                ? {
                                      messages: 1,
                                      rows: [
                                          { status: 'failed', reason: loggedReason },
                                          { status: 'queued', reason: '' },
                                      ],
                                  }
                                : { messages: 0, rows: [] }
                        )
                    )
                    const refusedIds = emailStatusRows()
                        .filter(
                            (row) =>
                                [accepted.to, refused.to].some((to) => to === row.recipient) &&
                                row.message_id !== acceptedId
                        )
                        .map((row) => row.message_id)
                    expect(new Set(refusedIds).size).toEqual(loggedReason ? 2 : 0)
                    expect(
                        emailStatusRows()
                            .filter((row) => row.message_id === acceptedId)
                            .map(({ status }) => status)
                    ).toEqual(['queued'])
                }
            )

            it('refuses a whole batch of a marketing email when the team is over its email quota, without waiting on its recipients', async () => {
                await setTeamQuotaLimited(hub, team, 'workflow_emails', true)
                const read = stallSuppressionReads()
                api['transactionalEmail']['refusalDeadline'] = () => new Promise<void>(() => {})
                // An address no other test sends to, so no cached verdict answers before the held read.
                const fresh = recipient(`ada-${new UUIDT().toString()}@example.com`)
                try {
                    const marketingFlow = await insertHogFlow(transactionalFlow('api', 'active', 'marketing'))

                    const res = await supertest(app)
                        .post(`/api/projects/${team.id}/hog_flows/${marketingFlow.id}/${TEMPLATE}`)
                        .set({
                            Authorization: `Bearer ${mintToken(team.id, marketingFlow.id, { claims: { kind: 'template_batch' } })}`,
                        })
                        .send({ variables: body.variables, recipients: [fresh] })
                    await read.reached

                    expect(res.status).toEqual(429)
                    expect(res.body).toEqual({ error: 'quota_limited' })
                    expect(intakeRecords()).toEqual([])
                } finally {
                    await setTeamQuotaLimited(hub, team, 'workflow_emails', false)
                }
            })

            it.each([
                [
                    'a repeated idempotency key',
                    TEMPLATE,
                    () => {
                        const ada = recipient('ada@example.com')
                        return {
                            recipients: [ada, recipient('bo@example.com', { idempotency_key: ada.idempotency_key })],
                        }
                    },
                ],
                [
                    'copies on its send',
                    CODE,
                    () => ({
                        send: { ...codeSend, cc: ['cy@example.com'] },
                        recipients: [recipient('ada@example.com')],
                    }),
                ],
                [
                    'a message category on its send',
                    CODE,
                    () => ({
                        send: { ...codeSend, category: { id: 'news', type: 'marketing' } },
                        recipients: [recipient('ada@example.com')],
                    }),
                ],
            ])(
                'refuses a whole batch carrying %s and sends to none of its recipients',
                async (_case, route, payload) => {
                    const res = await sendBatch(route, payload())

                    expect([res.status, res.body]).toEqual([400, { error: 'invalid_request' }])
                    expect(intakeRecords()).toEqual([])
                }
            )

            it.each([
                ['transactional_email/batch', null],
                ['transactional_email/send/batch', 'code_send'],
                ['transactional_email/batch', 'code_send_batch'],
                ['transactional_email', 'template_batch'],
                ['transactional_email/send', 'code_send_batch'],
            ])('refuses %s with a token of kind %s and sends nothing', async (route, kind) => {
                const payload = route.endsWith('/batch')
                    ? { recipients: [recipient('ada@example.com')] }
                    : route.endsWith('/send')
                      ? { ...body, send: codeSend }
                      : body

                const res = await sendOn(route, hogFlow.id, { Authorization: authorizationFor(kind) }, payload)

                expect(res.status).toEqual(401)
                expect(intakeRecords()).toEqual([])
                expect(await storedRuns()).toEqual([])
            })

            it('answers a retryable error and publishes nothing when the team lookup fails', async () => {
                jest.spyOn(api['deps'].teamManager, 'getTeam').mockRejectedValue(new Error('connection reset'))

                const res = await sendBatch(TEMPLATE, {
                    variables: body.variables,
                    recipients: [recipient('ada@example.com')],
                })

                expect([res.status, res.body]).toEqual([500, { error: 'internal_error' }])
                expect(intakeRecords()).toEqual([])
            })

            it.each([
                [
                    'its claim lookup',
                    () =>
                        api['transactionalEmail']['hogflowQueue'] as unknown as Record<
                            string,
                            (...args: unknown[]) => unknown
                        >,
                    'findIdempotencyKeys',
                    1,
                ],
                [
                    // On the second record, so a batch that published the first before encoding the next would fail.
                    'encoding its records',
                    () => intakeMessage as unknown as Record<string, (...args: unknown[]) => unknown>,
                    'encodeIntakeMessage',
                    2,
                ],
            ] as const)(
                'answers 503 and publishes nothing when the batch passes its publish deadline during %s',
                async (_stage, ownerOf, method, crossingCall) => {
                    const realNow = performance.now.bind(performance)
                    let skippedMs = 0
                    jest.spyOn(performance, 'now').mockImplementation(() => realNow() + skippedMs)
                    const owner = ownerOf()
                    const original = owner[method].bind(owner)
                    let calls = 0
                    jest.spyOn(owner, method).mockImplementation((...args: unknown[]) => {
                        if (++calls === crossingCall) {
                            skippedMs = BATCH_PUBLISH_DEADLINE_MS
                        }
                        return original(...args)
                    })

                    const res = await sendBatch(TEMPLATE, {
                        variables: body.variables,
                        recipients: [recipient('ada@example.com'), recipient('bo@example.com')],
                    })

                    expect([res.status, res.body]).toEqual([503, { error: 'deadline_exceeded' }])
                    expect(intakeRecords()).toEqual([])
                }
            )

            it('answers each recipient with its own broker result when one ack fails and another succeeds', async () => {
                const [unacked, acked] = [recipient('ada@example.com'), recipient('bo@example.com')]
                const outputs = api['transactionalEmail']['outputs']
                // The status rows' spy already wraps this instance's method, so the pass-through calls the class's own.
                const produce = Object.getPrototypeOf(outputs).produce as typeof outputs.produce
                jest.spyOn(outputs, 'produce').mockImplementation(((...args: Parameters<typeof produce>) =>
                    args[1].key === runIdOf(unacked)
                        ? Promise.reject(new Error('Broker: Request timed out'))
                        : produce.apply(outputs, args)) as typeof outputs.produce)

                const res = await sendBatch(TEMPLATE, { variables: body.variables, recipients: [unacked, acked] })

                expect(res.body.results).toEqual([
                    { status: 503, body: expect.objectContaining({ error: 'intake_unavailable' }) },
                    { status: 202, body: queuedAs(runIdOf(acked)) },
                ])
                expect(intakeRunsOf(intakeRecords()).map(({ id }) => id)).toEqual([runIdOf(acked)])
            })

            it('answers each recipient on its own when one is too large for the intake topic', async () => {
                const [large, small] = [
                    recipient('ada@example.com', { variables: { padding: 'x'.repeat(2 * 1024 * 1024) } }),
                    recipient('bo@example.com'),
                ]

                const res = await sendBatch(TEMPLATE, { variables: body.variables, recipients: [large, small] })

                expect(res.body.results).toEqual([
                    { status: 413, body: { error: 'message_too_large', invocation_id: runIdOf(large) } },
                    { status: 202, body: queuedAs(runIdOf(small)) },
                ])
                expect(intakeRunsOf(intakeRecords()).map(({ id }) => id)).toEqual([runIdOf(small)])
            })

            it.each([
                { copied: 50_000, ownKeysOfBo: ['b'], status: 200, error: undefined, published: 2 },
                { copied: 50_001, ownKeysOfBo: ['b', 'c'], status: 413, error: 'too_large', published: 0 },
            ])(
                'answers $status for a batch whose recipients copy $copied variable keys',
                async ({ ownKeysOfBo, status, error, published }) => {
                    const shared = Object.fromEntries(Array.from({ length: 24_999 }, (_, i) => [`v${i}`, i]))
                    const recipients = [
                        recipient('ada@example.com', { variables: { a: 1 } }),
                        recipient('bo@example.com', {
                            variables: Object.fromEntries(ownKeysOfBo.map((key) => [key, 1])),
                        }),
                    ]

                    const res = await sendBatch(TEMPLATE, { variables: shared, recipients })

                    expect([res.status, res.body.error]).toEqual([status, error])
                    expect(intakeRecords()).toHaveLength(published)
                }
            )

            it('refuses with 413 a batch whose variables nest deeper than its fingerprint can sort', async () => {
                const levels = 10_000
                const variables = `${'{"a":'.repeat(levels)}1${'}'.repeat(levels)}`
                const recipients = JSON.stringify([recipient('ada@example.com')])

                const res = await supertest(app)
                    .post(pathOf(TEMPLATE))
                    .set({ Authorization: authorizationFor(kindOf(TEMPLATE)), 'Content-Type': 'application/json' })
                    .send(`{"variables":${variables},"recipients":${recipients}}`)

                expect([res.status, res.body]).toEqual([413, { error: 'too_large' }])
                expect(intakeRecords()).toEqual([])
            })

            describe('on a pod of its own', () => {
                const served: { cdpApi: CdpApi; server: Server }[] = []
                const servedWith = async (
                    settings: Partial<Hub>,
                    options: Parameters<typeof setupExpressApp>[0] = {}
                ): Promise<{ app: express.Application }> => {
                    const ownQueue = new CyclotronJobQueuePostgresV2(100, hub)
                    await ownQueue.startAsProducer()
                    const cdpApi = new CdpApi({ ...hub, ...settings }, cdpDeps, {
                        hogQueue: createMockJobQueue(),
                        hogflowQueue: ownQueue,
                    })
                    const ownApp = setupExpressApp(options)
                    ownApp.use('/', cdpApi.router())
                    await new Promise<void>((listening) => {
                        served.push({ cdpApi, server: ownApp.listen(0, listening) })
                    })
                    return { app: ownApp }
                }
                const batchOf = (...recipients: Record<string, unknown>[]) => ({
                    variables: body.variables,
                    recipients,
                })
                afterEach(async () => {
                    await Promise.all(
                        served.splice(0).map(({ cdpApi, server }) => {
                            server.close()
                            return cdpApi.stop()
                        })
                    )
                })

                it('refuses with 503 a batch that arrives while another holds the pod cap, and frees the slot at the answer', async () => {
                    const { app: off } = await servedWith({ CDP_TRANSACTIONAL_EMAIL_BATCH_MAX_REQUESTS: 0 })
                    const { app: one } = await servedWith({ CDP_TRANSACTIONAL_EMAIL_BATCH_MAX_REQUESTS: 1 })
                    const pod = served[served.length - 1].cdpApi
                    const read = stallSuppressionReads()
                    let expire!: () => void
                    pod['transactionalEmail']['refusalDeadline'] = () => new Promise<void>((done) => (expire = done))
                    const holder = recipient(`ada-${new UUIDT().toString()}@example.com`)

                    const switchedOff = await sendBatchTo(off, TEMPLATE, batchOf(recipient('bo@example.com')))
                    const first = sendBatchTo(one, TEMPLATE, batchOf(holder)).then((answer) => answer)
                    await read.reached
                    const overlapping = await sendBatchTo(one, TEMPLATE, batchOf(recipient('cy@example.com')))
                    expire()
                    const held = await first
                    read.pass()
                    const after = await sendBatchTo(one, TEMPLATE, batchOf(recipient('di@example.com')))
                    read.release()

                    expect([switchedOff.status, switchedOff.body]).toEqual([503, { error: 'over_capacity' }])
                    expect([overlapping.status, overlapping.body]).toEqual([503, { error: 'over_capacity' }])
                    expect([held.status, after.status]).toEqual([200, 200])
                    expect(intakeRunsOf(intakeRecords()).map(({ distinctId }) => distinctId)).toEqual([
                        `person-${holder.to}`,
                        'person-di@example.com',
                    ])
                })

                it("refuses a batch from an organization holding its share across two teams, as not sendable for a workflow it cannot send, and admits another organization's", async () => {
                    const flowOf = async (teamId: number) => ({
                        teamId,
                        flowId: (await insertHogFlow({ ...transactionalFlow('api', 'active'), team_id: teamId })).id,
                    })
                    const ownTeam = { teamId: team.id, flowId: hogFlow.id }
                    const sameOrg = await flowOf(await createTeam(hub.postgres, team.organization_id))
                    const otherOrg = await flowOf(
                        await createTeam(hub.postgres, await createOrganization(hub.postgres))
                    )
                    const archivedOfOrg = {
                        teamId: sameOrg.teamId,
                        flowId: (
                            await insertHogFlow({ ...transactionalFlow('api', 'archived'), team_id: sameOrg.teamId })
                        ).id,
                    }
                    const { app: four } = await servedWith({ CDP_TRANSACTIONAL_EMAIL_BATCH_MAX_REQUESTS: 4 })
                    const sendAs = ({ teamId, flowId }: { teamId: number; flowId: string }, to: string) =>
                        supertest(four)
                            .post(`/api/projects/${teamId}/hog_flows/${flowId}/${TEMPLATE}`)
                            .set({
                                Authorization: `Bearer ${mintToken(teamId, flowId, { claims: { kind: kindOf(TEMPLATE) } })}`,
                            })
                            .send(batchOf(recipient(to)))
                            .then((answer) => answer)
                    const pod = served[served.length - 1].cdpApi
                    const read = stallSuppressionReads()
                    const expiries: (() => void)[] = []
                    pod['transactionalEmail']['refusalDeadline'] = () =>
                        new Promise<void>((done) => expiries.push(done))
                    const heldAt = (reached: Promise<void>, request: Promise<supertest.Response>) =>
                        Promise.race([
                            reached,
                            request.then(({ status }) => {
                                throw new Error(`a held batch answered ${status} before its suppression read`)
                            }),
                        ])

                    const holders: Promise<supertest.Response>[] = []
                    let thirdOfOrg: supertest.Response
                    let notSendableOfOrg: supertest.Response[]
                    let ofOtherOrg: supertest.Response
                    try {
                        holders.push(sendAs(ownTeam, `ada-${new UUIDT().toString()}@example.com`))
                        await heldAt(read.reached, holders[0])
                        const secondRead = read.next()
                        holders.push(sendAs(sameOrg, `bo-${new UUIDT().toString()}@example.com`))
                        await heldAt(secondRead, holders[1])
                        read.pass()
                        thirdOfOrg = await sendAs(sameOrg, 'cy@example.com')
                        notSendableOfOrg = [
                            await sendAs(archivedOfOrg, 'ed@example.com'),
                            await sendAs({ ...sameOrg, flowId: otherOrg.flowId }, 'fy@example.com'),
                        ]
                        ofOtherOrg = await sendAs(otherOrg, 'di@example.com')
                    } finally {
                        read.release()
                        expiries.forEach((expire) => expire())
                        await Promise.allSettled(holders)
                    }
                    const held = await Promise.all(holders)

                    expect([thirdOfOrg.status, thirdOfOrg.body]).toEqual([503, { error: 'over_capacity' }])
                    expect(notSendableOfOrg.map(({ status, body }) => [status, body])).toEqual([
                        [400, { error: 'not_sendable' }],
                        [400, { error: 'not_sendable' }],
                    ])
                    expect([ofOtherOrg.status, ofOtherOrg.body.results]).toEqual([
                        200,
                        [{ status: 202, body: expect.objectContaining({ status: 'queued' }) }],
                    ])
                    expect(held.map(({ status, body }) => [status, body.results[0].status])).toEqual([
                        [200, 202],
                        [200, 202],
                    ])
                })

                it.each([
                    [TEMPLATE, 200],
                    [CODE, 200],
                    [`${CODE}/extra`, 401],
                ])(
                    'lets a scoped token reach %s on a pod that requires the internal secret only as its pattern allows',
                    async (route, status) => {
                        const { app: guarded } = await servedWith({}, { internalApiSecret: 'internal-secret' })
                        const recipients = [recipient('ada@example.com')]

                        const res = await sendBatchTo(
                            guarded,
                            route as BatchRoute,
                            route === CODE ? { send: codeSend, recipients } : batchOf(...recipients)
                        )

                        expect(res.status).toEqual(status)
                    }
                )
            })
        })

        describe('cancel and reschedule of a scheduled send', () => {
            type ManageAction = 'cancel' | 'reschedule'
            const mintManageToken = (
                teamId: number,
                messageId: string,
                action: ManageAction,
                {
                    secret = 'local-dev-workflows-transactional-email-jwt',
                    audience = 'posthog:workflows:manage_transactional_email',
                }: { secret?: string; audience?: string } = {}
            ) => jwt.sign({ team_id: teamId, message_id: messageId, action }, secret, { audience, expiresIn: '2m' })
            const manage = (
                action: ManageAction,
                messageId: string,
                payload: Record<string, unknown> = {},
                headers: Record<string, string> = {
                    Authorization: `Bearer ${mintManageToken(team.id, messageId, action)}`,
                }
            ) =>
                supertest(app)
                    .post(`/api/projects/${team.id}/transactional_emails/${messageId}/${action}`)
                    .set(headers)
                    .send(payload)

            const sendFor = async (scheduledAt: string | undefined): Promise<string> => {
                const res = await send(
                    hogFlow.id,
                    { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` },
                    { ...body, ...(scheduledAt && { scheduled_at: scheduledAt }) }
                )
                expect(res.status).toEqual(202)
                return res.body.invocation_id
            }
            const scheduleSend = (): Promise<string> => sendFor(inDays(2))
            const claimedSend = async (): Promise<string> => {
                const id = await sendFor(undefined)
                expect(await idsAnEmailWorkerClaims()).toEqual([id])
                return id
            }
            const scheduledTime = async (id: string): Promise<string> =>
                new Date((await storedJob(id)).scheduled).toISOString()

            beforeEach(async () => {
                await useRealQueue()
            })

            afterEach(() => {
                api['transactionalEmail']['batchResolverProducer'] = null
            })

            it('moves and cancels a keyed scheduled send by its id, and dates every status row of it alike', async () => {
                const idempotencyKey = `key-${new UUIDT().toString()}`
                const sent = await send(
                    hogFlow.id,
                    { Authorization: `Bearer ${mintToken(team.id, hogFlow.id)}` },
                    { ...body, scheduled_at: inDays(2), idempotency_key: idempotencyKey }
                )
                const messageId = sent.body.invocation_id
                expect(messageId).toEqual(keyedRunId(team.id, 'transactional-email', idempotencyKey))

                const tooFar = await manage('reschedule', messageId, { scheduled_at: inDays(30.01) })
                const moved = await manage('reschedule', messageId, { scheduled_at: inDays(5) })
                const canceled = await manage('cancel', messageId)

                expect(tooFar.status).toEqual(400)
                expect(moved.status).toEqual(200)
                expect(canceled.status).toEqual(200)
                const rows = emailStatusRows().filter((row) => row.message_id === messageId)
                expect(rows.map((row) => row.status)).toEqual(['scheduled', 'scheduled', 'canceled'])
                expect(new Set(rows.map((row) => row.created_at)).size).toEqual(1)
            })

            it.each([
                ['loads', true],
                ['fails to load', false],
            ])(
                'cancels a moved send before a worker claims it, and counts the run once, when its workflow %s',
                async (_desc, flowLoads) => {
                    const producedToKafka = observeKafka()
                    const resultsEnabled = hub.HOG_INVOCATION_RESULTS_ENABLED
                    hub.HOG_INVOCATION_RESULTS_ENABLED = true
                    try {
                        const messageId = await scheduleSend()
                        expect((await manage('reschedule', messageId, { scheduled_at: inDays(5) })).status).toEqual(200)
                        if (!flowLoads) {
                            jest.spyOn(api['hogFlowManager'], 'getHogFlowCheckingPrimaryOnMiss').mockRejectedValue(
                                new Error('database unavailable')
                            )
                        }

                        const first = await manage('cancel', messageId)
                        const repeat = await manage('cancel', messageId)

                        expect(first.status).toEqual(200)
                        expect(first.body).toEqual({ id: messageId, status: 'canceled' })
                        expect(repeat.status).toEqual(200)
                        expect(repeat.body).toEqual(first.body)
                        expect((await storedJob(messageId)).status).toEqual('canceled')
                        expect(await idsAnEmailWorkerClaims()).toEqual([])
                        const versioned = versionedAppSourceId(hogFlow.id, hogFlow.version)
                        await waitForExpect(() =>
                            expect(
                                producedToKafka()
                                    .filter((row) => row.metric_name === 'canceled' || row.metric_name === 'triggered')
                                    .map((row) => [row.app_source, row.app_source_id, row.metric_name, row.count])
                                    .sort()
                            ).toEqual(
                                [
                                    ['hog_flow', hogFlow.id, 'canceled', 1],
                                    ['hog_flow', hogFlow.id, 'triggered', 1],
                                    ...(flowLoads
                                        ? [
                                              [HOG_FLOW_VERSION_APP_SOURCE, versioned, 'canceled', 1],
                                              [HOG_FLOW_VERSION_APP_SOURCE, versioned, 'triggered', 1],
                                          ]
                                        : []),
                                ].sort()
                            )
                        )
                        const lifecycleRows = producedToKafka().filter(
                            (row) => row.function_kind && row.invocation_id === messageId
                        )
                        const scheduledAt = lifecycleRows[0].scheduled_at
                        expect(lifecycleRows).toEqual(
                            ['running', 'canceled', 'canceled'].map((status) =>
                                expect.objectContaining({
                                    invocation_id: messageId,
                                    function_kind: 'hog_flow',
                                    function_id: hogFlow.id,
                                    status,
                                    scheduled_at: scheduledAt,
                                })
                            )
                        )
                        expect(emailStatusRows()).toEqual([
                            expect.objectContaining({ message_id: messageId, status: 'scheduled' }),
                            expect.objectContaining({ message_id: messageId, status: 'scheduled' }),
                            ...[1, 2].map(() =>
                                expect.objectContaining({
                                    message_id: messageId,
                                    status: 'canceled',
                                    recipient: body.to,
                                    function_id: hogFlow.id,
                                })
                            ),
                        ])
                    } finally {
                        hub.HOG_INVOCATION_RESULTS_ENABLED = resultsEnabled
                    }
                }
            )

            it.each([
                ['an unknown message', () => Promise.resolve(new UUIDT().toString()), 404, { error: 'not_found' }],
                ['a message a worker has claimed', claimedSend, 409, { error: 'already_sending' }],
            ])('answers a cancel of %s without a status row', async (_desc, messageFor, status, expected) => {
                const messageId = await messageFor()
                const rowsBefore = emailStatusRows().length

                const res = await manage('cancel', messageId)

                expect(res.status).toEqual(status)
                expect(res.body).toEqual(expected)
                expect(emailStatusRows()).toHaveLength(rowsBefore)
            })

            it('moves a scheduled send and records it scheduled again with its recipient and new time', async () => {
                const messageId = await scheduleSend()
                const scheduledAt = inDays(3)

                const res = await manage('reschedule', messageId, { scheduled_at: scheduledAt })

                expect(res.status).toEqual(200)
                expect(res.body).toEqual({ id: messageId, status: 'scheduled', scheduled_at: scheduledAt })
                expect(await scheduledTime(messageId)).toEqual(scheduledAt)
                expect(parseJSON((await storedJob(messageId)).state.toString())).toMatchObject({
                    state: { scheduledAt },
                })
                expect(emailStatusRows().at(-1)).toEqual(
                    expect.objectContaining({
                        message_id: messageId,
                        status: 'scheduled',
                        recipient: body.to,
                        function_id: hogFlow.id,
                        scheduled_at: toClickHouseTime(new Date(scheduledAt)),
                    })
                )
            })

            it('keeps the time of the reschedule that committed last when its status row arrives first', async () => {
                const messageId = await scheduleSend()
                const [earlier, later] = [inDays(3), inDays(4)]
                let releaseEarlier!: () => void
                const earlierHeld = new Promise<void>((resolve) => (releaseEarlier = resolve))
                const reschedule = manager.rescheduleUnclaimed.bind(manager)
                let reachedHold!: () => void
                const holding = new Promise<void>((resolve) => (reachedHold = resolve))
                jest.spyOn(manager, 'rescheduleUnclaimed').mockImplementationOnce(async (...args) => {
                    const result = await reschedule(...args)
                    reachedHold()
                    await earlierHeld
                    return result
                })

                const earlierRequest = manage('reschedule', messageId, { scheduled_at: earlier }).then((res) => res)
                await holding
                expect((await manage('reschedule', messageId, { scheduled_at: later })).status).toEqual(200)
                releaseEarlier()
                expect((await earlierRequest).status).toEqual(200)

                expect(await scheduledTime(messageId)).toEqual(later)
                const rows = emailStatusRows().filter((row) => row.status === 'scheduled')
                const latest = rows.reduce((a, b) => (BigInt(String(b.version)) > BigInt(String(a.version)) ? b : a))
                expect(latest.scheduled_at).toEqual(toClickHouseTime(new Date(later)))
            })

            it.each([
                ['a time that has passed', 0],
                ['a time that has passed, for a message older than 30 days', 31 * DAY_MS],
            ])('moves a keyed send to now for %s', async (_desc, messageAgeMs) => {
                const messageId = new UUIDT(Date.now() - messageAgeMs).toString()
                await manager.createJob({
                    id: messageId,
                    teamId: team.id,
                    functionId: hogFlow.id,
                    queueName: 'email',
                    scheduled: new Date(Date.now() + DAY_MS),
                    state: Buffer.from(
                        JSON.stringify({
                            state: { idempotencyKey: { hash: `hash-${messageId}`, fingerprint: 'request' } },
                        })
                    ),
                })
                const before = Date.now()

                const res = await manage('reschedule', messageId, {
                    scheduled_at: new Date(before - 60_000).toISOString(),
                })

                expect(res.status).toEqual(200)
                const movedTo = new Date(res.body.scheduled_at).getTime()
                expect(movedTo).toBeGreaterThanOrEqual(before)
                expect(movedTo).toBeLessThanOrEqual(Date.now())
                expect(await scheduledTime(messageId)).toEqual(res.body.scheduled_at)
                expect(await idsAnEmailWorkerClaims()).toEqual([messageId])
            })

            it.each([
                [
                    'a time more than 30 days after the message was created',
                    () => ({ scheduled_at: inDays(30.01) }),
                    400,
                    { error: 'invalid_scheduled_at', reason: 'too_far' },
                ],
                ['a time that is not a time', () => ({ scheduled_at: 'tomorrow' }), 400, { error: 'invalid_request' }],
                ['no time', () => ({}), 400, { error: 'invalid_request' }],
            ])('refuses a reschedule to %s and changes nothing', async (_desc, payload, status, expected) => {
                const messageId = await scheduleSend()
                const scheduledBefore = await scheduledTime(messageId)
                const rowsBefore = emailStatusRows().length

                const res = await manage('reschedule', messageId, payload())

                expect(res.status).toEqual(status)
                expect(res.body).toMatchObject(expected)
                expect(await scheduledTime(messageId)).toEqual(scheduledBefore)
                expect(emailStatusRows()).toHaveLength(rowsBefore)
            })

            it.each([
                ['an unknown message', () => Promise.resolve(new UUIDT().toString()), 404, { error: 'not_found' }],
                ['a message a worker has claimed', claimedSend, 409, { error: 'already_sending' }],
                [
                    'a canceled message',
                    async () => {
                        const id = await scheduleSend()
                        expect((await manage('cancel', id)).status).toEqual(200)
                        return id
                    },
                    409,
                    { error: 'canceled' },
                ],
            ])('answers a reschedule of %s without a status row', async (_desc, messageFor, status, expected) => {
                const messageId = await messageFor()
                const rowsBefore = emailStatusRows().length

                const res = await manage('reschedule', messageId, { scheduled_at: inDays(2) })

                expect(res.status).toEqual(status)
                expect(res.body).toEqual(expected)
                expect(emailStatusRows()).toHaveLength(rowsBefore)
            })

            describe.each(['cancel', 'reschedule'] as const)('on %s', (action) => {
                const otherAction: ManageAction = action === 'cancel' ? 'reschedule' : 'cancel'
                it.each<[string, (messageId: string) => Record<string, string>]>([
                    ['no token', () => ({})],
                    [
                        "another team's token",
                        (messageId) => ({ Authorization: `Bearer ${mintManageToken(team.id + 1, messageId, action)}` }),
                    ],
                    [
                        'a token signed with another key',
                        (messageId) => ({
                            Authorization: `Bearer ${mintManageToken(team.id, messageId, action, {
                                secret: 'not-the-signing-key',
                            })}`,
                        }),
                    ],
                    [
                        'a send token',
                        (messageId) => ({
                            Authorization: `Bearer ${mintManageToken(team.id, messageId, action, {
                                audience: 'posthog:workflows:send_transactional_email',
                            })}`,
                        }),
                    ],
                    [
                        "another message's token",
                        () => ({
                            Authorization: `Bearer ${mintManageToken(team.id, new UUIDT().toString(), action)}`,
                        }),
                    ],
                    [
                        "the other action's token",
                        (messageId) => ({
                            Authorization: `Bearer ${mintManageToken(team.id, messageId, otherAction)}`,
                        }),
                    ],
                ])('rejects a request with %s and leaves the send as it was', async (_desc, headers) => {
                    const messageId = await scheduleSend()
                    const before = await storedJob(messageId)

                    const res = await manage(action, messageId, { scheduled_at: inDays(3) }, headers(messageId))

                    expect(res.status).toEqual(401)
                    expect(await storedJob(messageId)).toEqual(before)
                })

                it('fails closed when the transactional email JWT key is not provisioned', async () => {
                    const messageId = await scheduleSend()
                    const before = await storedJob(messageId)
                    const savedJwt = api['transactionalEmail']['manageTransactionalEmailJwt']
                    api['transactionalEmail']['manageTransactionalEmailJwt'] = new ScopedServiceJwt(
                        PosthogJwtAudience.WORKFLOWS_MANAGE_TRANSACTIONAL_EMAIL,
                        ''
                    )
                    try {
                        const res = await manage(action, messageId, { scheduled_at: inDays(3) })

                        expect(res.status).toEqual(503)
                        expect(await storedJob(messageId)).toEqual(before)
                    } finally {
                        api['transactionalEmail']['manageTransactionalEmailJwt'] = savedJwt
                    }
                })
            })
        })
    })

    describe('hogflow batch job resume', () => {
        let mockResume: jest.Mock
        const batchJobId = new UUIDT().toString().toLowerCase()
        const flowId = new UUIDT().toString().toLowerCase()

        // Raw audience literal and Python claim names: the wire contract with Django's
        // WORKFLOWS_RESUME_BATCH_JWT_PURPOSE.
        const mintBatchResumeToken = (
            claims: Record<string, unknown>,
            { secret = 'local-dev-workflows-step-resume-jwt', audience = 'posthog:workflows:resume_batch' } = {}
        ) => jwt.sign(claims, secret, { audience, expiresIn: '2m' })
        const resumeAuth = (teamId: number, claims: Record<string, unknown> = {}) => ({
            Authorization: `Bearer ${mintBatchResumeToken({
                team_id: teamId,
                hog_flow_id: flowId,
                batch_job_id: batchJobId,
                ...claims,
            })}`,
        })

        beforeEach(() => {
            mockResume = jest.fn()
            api['batchResolverProducer'] = fakeJobProducer({ resumeParkedBatchResolver: mockResume })
        })

        afterEach(() => {
            api['batchResolverProducer'] = null
        })

        it.each([
            ['resumed', 200],
            ['already_resumed', 200],
            ['job_running', 409],
            ['job_completed', 200],
            ['job_failed', 200],
            ['job_missing', 200],
        ])('answers %s with %s, so only a running resolver is retried', async (outcome, status) => {
            mockResume.mockResolvedValue(outcome)

            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${flowId}/batch_jobs/${batchJobId}/resume`)
                .set(resumeAuth(team.id))
                .send({})

            expect(res.status).toEqual(status)
            expect(res.body).toEqual({ outcome })
            expect(mockResume).toHaveBeenCalledWith({ teamId: team.id, functionId: flowId, batchJobId })
        })

        it("rejects another run's token", async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${flowId}/batch_jobs/${batchJobId}/resume`)
                .set(resumeAuth(team.id, { batch_job_id: new UUIDT().toString() }))
                .send({})

            expect(res.status).toEqual(401)
            expect(mockResume).not.toHaveBeenCalled()
        })
    })

    describe('hogflow cancel invocations auth', () => {
        let mockCancelJobs: jest.Mock

        // Built with the raw audience literal and Python claim names: this is the wire contract
        // with Django's WORKFLOWS_CANCEL_INVOCATIONS_JWT_PURPOSE, so drift on either side breaks here.
        const mintCancelToken = (
            teamId: number,
            hogFlowId: string,
            { secret = 'local-dev-workflows-cancel-jwt', audience = 'posthog:workflows:cancel_invocations' } = {}
        ) => jwt.sign({ team_id: teamId, hog_flow_id: hogFlowId }, secret, { audience, expiresIn: '2m' })

        // No hog flow row exists for this id: cancel deliberately skips the flow lookup so it
        // keeps working for flows deleted with runs still parked.
        const cancelFlowId = new UUIDT().toString()
        const cancelAuth = (teamId: number, hogFlowId: string) => ({
            Authorization: `Bearer ${mintCancelToken(teamId, hogFlowId)}`,
        })

        beforeEach(() => {
            mockCancelJobs = jest.fn().mockResolvedValue({ marked: 3, remaining: 0, done: true })
            api['batchResolverProducer'] = fakeJobProducer({ cancelJobs: mockCancelJobs })
        })

        afterEach(() => {
            api['batchResolverProducer'] = null
        })

        it('accepts a Django-minted token and marks the flagged jobs', async () => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${cancelFlowId}/invocations/cancel`)
                .set(cancelAuth(team.id, cancelFlowId))
                .send({ all: true })

            expect(res.status).toEqual(200)
            expect(res.body).toEqual({ marked: 3, remaining: 0, done: true })
            expect(mockCancelJobs).toHaveBeenCalledWith(
                expect.objectContaining({ teamId: team.id, functionId: cancelFlowId, all: true })
            )
        })

        // A version-aware id check rejects every id the runs list hands the Cancel action,
        // because the invocation store issues UUIDTs. Only the shape must hold, to keep a
        // malformed id away from cancelJobs' ::uuid[] bind.
        it.each([
            ['ids the invocation store issues', [new UUIDT().toString(), new UUIDT().toString()], 200],
            ['an id that is not UUID-shaped', ['not-a-uuid'], 400],
        ])('cancelling by %s', async (_desc, invocationIds, expectedStatus) => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${cancelFlowId}/invocations/cancel`)
                .set(cancelAuth(team.id, cancelFlowId))
                .send({ invocation_ids: invocationIds })

            expect(res.status).toEqual(expectedStatus)
            if (expectedStatus === 200) {
                expect(mockCancelJobs).toHaveBeenCalledWith(expect.objectContaining({ jobIds: invocationIds }))
            } else {
                expect(mockCancelJobs).not.toHaveBeenCalled()
            }
        })

        it.each([
            ['no token', () => ({})],
            [
                'a token signed with the wrong key',
                () => ({
                    Authorization: `Bearer ${mintCancelToken(team.id, cancelFlowId, { secret: 'wrong-key' })}`,
                }),
            ],
            [
                "another workflow's token",
                () => ({ Authorization: `Bearer ${mintCancelToken(team.id, new UUIDT().toString())}` }),
            ],
            ["another team's token", () => ({ Authorization: `Bearer ${mintCancelToken(team.id + 1, cancelFlowId)}` })],
            [
                // Cancel and reschedule use separate keys now, so a reschedule-audience token is
                // rejected on audience regardless of which key signed it.
                'a reschedule-audience token',
                () => ({
                    Authorization: `Bearer ${mintCancelToken(team.id, cancelFlowId, {
                        audience: 'posthog:workflows:reschedule_parked',
                    })}`,
                }),
            ],
            [
                // The cancel key is dedicated: a cancel-audience token signed with the reschedule
                // sweep's key must be rejected, or splitting the keys would buy no real isolation.
                'a token signed with the reschedule key',
                () => ({
                    Authorization: `Bearer ${mintCancelToken(team.id, cancelFlowId, {
                        secret: 'local-dev-workflows-reschedule-jwt',
                    })}`,
                }),
            ],
        ])('rejects a request with %s', async (_desc, headers) => {
            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${cancelFlowId}/invocations/cancel`)
                .set(headers())
                .send({ all: true })

            expect(res.status).toEqual(401)
            expect(mockCancelJobs).not.toHaveBeenCalled()
        })

        it('fails closed when the cancel JWT key is not provisioned', async () => {
            const savedJwt = api['cancelInvocationsJwt']
            api['cancelInvocationsJwt'] = new ScopedServiceJwt(PosthogJwtAudience.WORKFLOWS_CANCEL_INVOCATIONS, '')
            try {
                const res = await supertest(app)
                    .post(`/api/projects/${team.id}/hog_flows/${cancelFlowId}/invocations/cancel`)
                    .set(cancelAuth(team.id, cancelFlowId))
                    .send({ all: true })

                expect(res.status).toEqual(503)
                expect(mockCancelJobs).not.toHaveBeenCalled()
            } finally {
                api['cancelInvocationsJwt'] = savedJwt
            }
        })
    })

    describe('hogflow cancel batch job auth', () => {
        let mockCancelJobs: jest.Mock

        // Built with the raw audience literal and Python claim names: this is the wire contract
        // with Django's WORKFLOWS_CANCEL_BATCH_JWT_PURPOSE, so drift on either side breaks here.
        const batchFlowId = new UUIDT().toString()
        const batchJobId = new UUIDT().toString()

        const mintBatchToken = (
            teamId: number,
            hogFlowId: string,
            {
                secret = 'local-dev-workflows-cancel-jwt',
                audience = 'posthog:workflows:cancel_batch',
                batchJob = batchJobId,
            } = {}
        ) =>
            jwt.sign({ team_id: teamId, hog_flow_id: hogFlowId, batch_job_id: batchJob }, secret, {
                audience,
                expiresIn: '2m',
            })
        const batchAuth = (teamId: number, hogFlowId: string) => ({
            Authorization: `Bearer ${mintBatchToken(teamId, hogFlowId)}`,
        })
        const batchCancelUrl = (teamId: number) =>
            `/api/projects/${teamId}/hog_flows/${batchFlowId}/batch_jobs/${batchJobId}/cancel`

        beforeEach(() => {
            mockCancelJobs = jest.fn().mockResolvedValue({ marked: 2, remaining: 0, done: true })
            api['batchResolverProducer'] = fakeJobProducer({ cancelJobs: mockCancelJobs })
        })

        afterEach(() => {
            api['batchResolverProducer'] = null
        })

        it('accepts a Django-minted token and sweeps the batch run', async () => {
            const res = await supertest(app).post(batchCancelUrl(team.id)).set(batchAuth(team.id, batchFlowId)).send({})

            expect(res.status).toEqual(200)
            expect(res.body).toEqual({ marked: 2, remaining: 0, done: true })
            expect(mockCancelJobs).toHaveBeenCalledWith(
                expect.objectContaining({ teamId: team.id, functionId: batchFlowId, parentRunId: batchJobId })
            )
        })

        it.each([
            ['no token', () => ({})],
            [
                'a token signed with the wrong key',
                () => ({
                    Authorization: `Bearer ${mintBatchToken(team.id, batchFlowId, { secret: 'wrong-key' })}`,
                }),
            ],
            [
                "another workflow's token",
                () => ({ Authorization: `Bearer ${mintBatchToken(team.id, new UUIDT().toString())}` }),
            ],
            ["another team's token", () => ({ Authorization: `Bearer ${mintBatchToken(team.id + 1, batchFlowId)}` })],
            [
                // A captured token must not be replayable against a sibling batch run of the
                // same workflow: the batch_job_id claim has to match the URL.
                "another batch run's token",
                () => ({
                    Authorization: `Bearer ${mintBatchToken(team.id, batchFlowId, {
                        batchJob: new UUIDT().toString(),
                    })}`,
                }),
            ],
            [
                // The two cancel purposes share the cancel key, so the audience is the only thing
                // keeping an invocations-cancel token out of the batch route.
                'an invocations-cancel-audience token',
                () => ({
                    Authorization: `Bearer ${mintBatchToken(team.id, batchFlowId, {
                        audience: 'posthog:workflows:cancel_invocations',
                    })}`,
                }),
            ],
        ])('rejects a request with %s', async (_desc, headers) => {
            const res = await supertest(app).post(batchCancelUrl(team.id)).set(headers()).send({})

            expect(res.status).toEqual(401)
            expect(mockCancelJobs).not.toHaveBeenCalled()
        })

        it('fails closed when the batch cancel JWT key is not provisioned', async () => {
            const savedJwt = api['cancelBatchJwt']
            api['cancelBatchJwt'] = new ScopedServiceJwt(PosthogJwtAudience.WORKFLOWS_CANCEL_BATCH, '')
            try {
                const res = await supertest(app)
                    .post(batchCancelUrl(team.id))
                    .set(batchAuth(team.id, batchFlowId))
                    .send({})

                expect(res.status).toEqual(503)
                expect(mockCancelJobs).not.toHaveBeenCalled()
            } finally {
                api['cancelBatchJwt'] = savedJwt
            }
        })
    })

    // The test panel POSTs to /hog_flows/:id/invocations and runs the executor in-process —
    // it never enqueues into cyclotron. If the executor routes an email action onto the
    // dedicated email queue, nothing services that job and the workflow stalls on a
    // "Workflow will pause until …" log. The handler forces `isTest: true` so the
    // email branch always goes through EmailService directly on this path.
    describe('hog_flows/:id/invocations — email actions are sent inline despite queue routing', () => {
        let emailSpy: jest.SpyInstance
        let hogFlowId: string

        beforeEach(async () => {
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
                id: 'template-cdp-api-test-panel-email',
                name: 'CDP API Test Panel Email',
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
                                template_id: 'template-cdp-api-test-panel-email',
                                inputs: {
                                    email: {
                                        value: {
                                            to: { email: 'recipient@example.com', name: 'Recipient' },
                                            from: { integrationId: 1, email: 'sender@posthog.com' },
                                            subject: 'Test panel email',
                                            text: 'hello from test panel',
                                            html: '<p>hello from test panel</p>',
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
            const inserted = await insertHogFlow(hogFlow)
            hogFlowId = inserted.id

            // Stub EmailService so the test doesn't depend on a running maildev SMTP. The spy
            // captures whether the inline path was taken — that's the assertion that proves the fix.
            emailSpy = jest
                .spyOn(api['hogExecutorAsync']['deps'].emailService, 'executeSendEmail')
                .mockImplementation((invocation: any) =>
                    Promise.resolve({
                        invocation,
                        finished: true,
                        emailSendResult: { status: 'accepted' },
                        logs: [],
                        metrics: [
                            {
                                team_id: invocation.teamId,
                                app_source_id: invocation.parentRunId ?? invocation.functionId,
                                instance_id: invocation.state.actionId || invocation.id,
                                metric_kind: 'email',
                                metric_name: 'email_sent',
                                count: 1,
                            },
                        ],
                        capturedPostHogEvents: [],
                        warehouseWebhookPayloads: [],
                        messageAssets: [],
                        conversionWatchers: [],
                    })
                )
        })

        afterEach(() => {
            emailSpy.mockRestore()
        })

        it.each([
            { status: 'accepted' },
            { status: 'skipped', reason: 'The recipient has no reachable mail servers.' },
        ])('returns the inline email outcome %j without routing to the email queue', async (emailSendResult) => {
            emailSpy.mockImplementation((invocation: any) =>
                Promise.resolve({
                    invocation,
                    finished: true,
                    emailSendResult,
                    logs: [],
                    metrics: [],
                    capturedPostHogEvents: [],
                    warehouseWebhookPayloads: [],
                    messageAssets: [],
                    conversionWatchers: [],
                })
            )
            const res = await supertest(app).post(`/api/projects/${team.id}/hog_flows/${hogFlowId}/invocations`).send({
                globals,
                configuration: {},
                current_action_id: 'email_1',
            })

            expect(res.status).toBe(200)
            expect(res.body.status).toBe('success')
            expect(res.body.emailSendResult).toEqual(emailSendResult)
            expect(res.body.errors).toEqual([])
            // EmailService was called inline — proving the test endpoint forced inline delivery
            // even though the team would normally be routed to the email queue.
            expect(emailSpy).toHaveBeenCalledTimes(1)
            // The "Workflow will pause until …" log only appears when the executor routes the
            // invocation to a different queue. It must NOT be present on the test panel response.
            const pauseLog = res.body.logs.find((l: any) =>
                String(l.message ?? '').startsWith('Workflow will pause until')
            )
            expect(pauseLog).toBeUndefined()
            // executeCurrentAction advances past the email step after the inline send — the
            // response's nextActionId proves the workflow continued to the next action.
            expect(res.body.nextActionId).toBe('exit')
        })
    })
    describe('transactional push', () => {
        let mockQueueInvocations: jest.Mock
        let produceOutput: jest.SpyInstance
        const body = { distinct_id: 'distinct_A_1', variables: { order_id: '42' } }

        const sha256 = (value: string): string => createHash('sha256').update(value).digest('hex')
        const pushKey = 'local-dev-workflows-transactional-push-jwt'
        const bodyMac = (payload: Record<string, unknown>): string =>
            transactionalPushMacs(pushKey, 'body', JSON.stringify(payload))[0]
        const personMac = (distinctId: string): string => transactionalPushMacs(pushKey, 'person', distinctId)[0]
        const mintToken = (
            hogFlowId: string,
            claims: Record<string, string | undefined> = {},
            {
                secret = 'local-dev-workflows-transactional-push-jwt',
                audience = 'posthog:workflows:send_transactional_push',
                expiresIn = '2m',
            }: { secret?: string; audience?: string; expiresIn?: string | null } = {}
        ) =>
            jwt.sign(
                {
                    team_id: team.id,
                    hog_flow_id: hogFlowId,
                    person_mac: personMac(body.distinct_id),
                    body_mac: bodyMac(body),
                    jti: randomUUID(),
                    ...claims,
                },
                secret,
                expiresIn === null ? { audience } : { audience, expiresIn }
            )
        const toRequestPerson = { distinctId: { value: '{{ event.distinct_id }}', templating: 'liquid' } }
        const pushFlow = (
            status: HogFlow['status'] = 'active',
            stepType = 'function_push',
            inputs: Record<string, any> = toRequestPerson,
            pushSteps = 1,
            afterTrigger = 'push',
            afterPush = 'exit'
        ): HogFlow => {
            const flow = new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus(status)
                .withExitCondition('exit_only_at_end')
                .withWorkflow({
                    actions: {
                        trigger: { type: 'trigger', config: { type: 'api' } },
                        push: {
                            type: stepType as any,
                            config: {
                                template_id: stepType === 'function_push' ? 'template-native-push' : 'template-email',
                                inputs,
                                message_category_type: 'transactional',
                            },
                        },
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [
                        { from: 'trigger', to: afterTrigger, type: 'continue' },
                        { from: 'push', to: afterPush, type: 'continue' },
                    ],
                })
                .build()
            const step = flow.actions.find((action) => action.id === 'push')!
            for (let i = 1; i < pushSteps; i++) {
                flow.actions.push({ ...step, id: `push-${i}` })
            }
            return flow
        }
        const send = (
            flowId: string,
            payload: Record<string, unknown> = body,
            token = mintToken(flowId, {
                person_mac: personMac(payload.distinct_id as string),
                body_mac: bodyMac(payload),
            })
        ) =>
            supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${flowId}/transactional_push`)
                .set({ Authorization: `Bearer ${token}` })
                .send(payload)

        const produced = () =>
            produceOutput.mock.calls
                .filter(([output]) => output.startsWith('cdp_intake_'))
                .map(([, message]) => message)
        const openedJob = (message: IngestionOutputMessage) => {
            const { job, teamId } = parseJSON(message.value!.toString())
            const opener = new EncryptedFields(hub.CDP_SEALED_STATE_KEYS)
            return { ...job, state: openSealedState(job.state, { id: job.id, teamId }, opener) }
        }
        const sensitive = (flow: HogFlow): HogFlow => {
            const step = flow.actions.find((action) => action.type === 'function_push')!
            step.config = { ...step.config, sensitive: true } as typeof step.config
            return flow
        }

        let sealedStateKeys: string
        beforeEach(() => {
            sealedStateKeys = api['config'].CDP_SEALED_STATE_KEYS
            mockQueueInvocations = jest.fn().mockResolvedValue(undefined)
            api['transactionalPush']['hogflowQueue'] = createMockJobQueue()
            jest.spyOn(api['transactionalPush']['hogflowQueue'], 'queueInvocations').mockImplementation(
                mockQueueInvocations
            )
            produceOutput = jest.spyOn(api['transactionalPush']['outputs'], 'produce').mockResolvedValue(undefined)
        })

        afterEach(() => {
            api['config'].CDP_SEALED_STATE_KEYS = sealedStateKeys
            jest.restoreAllMocks()
        })

        it('produces one sealed run for the person to the push topic, and leaves the insert to its consumer', async () => {
            const hogFlow = await insertHogFlow(pushFlow())

            const res = await send(hogFlow.id)

            expect(res.status).toEqual(202)
            expect(res.body).toEqual({ status: 'queued', invocation_id: expect.any(String), replayed: false })
            expect(produceOutput.mock.calls.filter(([output]) => output.startsWith('cdp_intake_'))).toEqual([
                ['cdp_intake_msk_transactional_push', expect.objectContaining({ key: res.body.invocation_id })],
            ])
            const [message] = produced()
            expect(message.value!.toString()).not.toContain('order_id')
            expect(openedJob(message)).toMatchObject({
                id: res.body.invocation_id,
                functionId: hogFlow.id,
                queueName: 'hogflow',
                state: {
                    state: {
                        event: { event: '$transactional_push', distinct_id: 'distinct_A_1', properties: {} },
                        variables: { order_id: '42' },
                        triggerMetricPending: true,
                        transactionalPush: true,
                        transactionalPushStep: pushStepDigestOf(hogFlow),
                    },
                },
            })
            expect(mockQueueInvocations).not.toHaveBeenCalled()
        })

        const emailKey = {
            secret: 'local-dev-workflows-transactional-email-jwt',
            audience: 'posthog:workflows:send_transactional_email',
        }
        it.each<[string, string, (flowId: string) => string]>([
            ['a token signed with the email key', 'transactional_push', (id) => mintToken(id, {}, emailKey)],
            [
                'a token for the email audience signed with the push key',
                'transactional_push',
                (id) => mintToken(id, {}, { audience: emailKey.audience }),
            ],
            ['a push token on the email route', 'transactional_email', (id) => mintToken(id)],
            [
                'a token minted for another person',
                'transactional_push',
                (id) => mintToken(id, { person_mac: personMac('B') }),
            ],
            ['a token without a person', 'transactional_push', (id) => mintToken(id, { person_mac: undefined })],
            ['a token without an id', 'transactional_push', (id) => mintToken(id, { jti: undefined })],
            [
                'a token signed for another message',
                'transactional_push',
                (id) => mintToken(id, { body_mac: bodyMac({ ...body, variables: { order_id: '1' } }) }),
            ],
            ['a token without a message hash', 'transactional_push', (id) => mintToken(id, { body_mac: undefined })],
            [
                'a token carrying a plain hash of the message',
                'transactional_push',
                (id) => mintToken(id, { body_mac: sha256(JSON.stringify(body)) }),
            ],
            [
                'a token carrying a plain hash of the person',
                'transactional_push',
                (id) => mintToken(id, { person_mac: sha256(body.distinct_id) }),
            ],
            [
                'a token that outlives the record of its use',
                'transactional_push',
                (id) => mintToken(id, {}, { expiresIn: '20m' }),
            ],
            ['a token that never expires', 'transactional_push', (id) => mintToken(id, {}, { expiresIn: null })],
            [
                'a token whose expiry, with the clock tolerance, outlives the record of its use',
                'transactional_push',
                (id) => mintToken(id, {}, { expiresIn: '590s' }),
            ],
        ])('refuses %s', async (_name, route, tokenFor) => {
            const hogFlow = await insertHogFlow(pushFlow())

            const res = await supertest(app)
                .post(`/api/projects/${team.id}/hog_flows/${hogFlow.id}/${route}`)
                .set({ Authorization: `Bearer ${tokenFor(hogFlow.id)}` })
                .send({ ...body, to: 'user@example.com' })

            expect(res.status).toEqual(401)
            expect(produced()).toEqual([])
        })

        it('refuses a token used a second time', async () => {
            const hogFlow = await insertHogFlow(pushFlow())
            const token = mintToken(hogFlow.id)

            const counted = () =>
                api['transactionalPush']['redis'].useClient({ name: 'test' }, (client) =>
                    client.get(`@posthog/cdp/transactional-push-rate/${team.id}/${Math.floor(Date.now() / 60_000)}`)
                )

            const first = await send(hogFlow.id, body, token)
            const countedAfterFirst = await counted()
            const second = await send(hogFlow.id, body, token)

            expect([first.status, second.status]).toEqual([202, 401])
            expect(produced()).toHaveLength(1)
            expect(await counted()).toEqual(countedAfterFirst)
        })

        it.each<[string, () => Promise<never>]>([
            ['fails', () => Promise.reject(new Error('READONLY'))],
            ['never answers', () => new Promise<never>(() => {})],
        ])('refuses a send when the token write %s', async (_name, write) => {
            const hogFlow = await insertHogFlow(pushFlow())
            const useClient = api['transactionalPush']['redis'].useClient
            jest.spyOn(api['transactionalPush']['redis'], 'useClient').mockImplementationOnce((options) =>
                useClient(options, write)
            )

            const res = await send(hogFlow.id)

            expect([res.status, res.body]).toEqual([503, { error: 'token_check_unavailable' }])
            expect(produced()).toEqual([])
        })

        it.each<[string, () => Promise<void>, number, string]>([
            [
                'is over the rate a project can send at',
                async () => {
                    const minute = Math.floor(Date.now() / 60_000)
                    await api['transactionalPush']['redis'].useClient({ name: 'test' }, async (client) => {
                        for (const window of [minute, minute + 1]) {
                            const key = `@posthog/cdp/transactional-push-rate/${team.id}/${window}`
                            await client.set(key, TRANSACTIONAL_PUSH_TEAM_REQUESTS_PER_MINUTE, 'EX', 120)
                        }
                    })
                },
                429,
                'rate_limited',
            ],
            [
                "can't check the rate",
                () => {
                    jest.spyOn(api['transactionalPush']['redis'], 'usePipeline').mockResolvedValueOnce(null)
                    return Promise.resolve()
                },
                503,
                'token_check_unavailable',
            ],
        ])('refuses a send when the project %s', async (_name, arrange, status, error) => {
            const hogFlow = await insertHogFlow(pushFlow())
            await arrange()

            try {
                const res = await send(hogFlow.id)

                expect([res.status, res.body]).toEqual([status, { error }])
                expect(produced()).toEqual([])
            } finally {
                await api['transactionalPush']['redis'].useClient({ name: 'test' }, async (client) => {
                    const keys = await client.keys(`@posthog/cdp/transactional-push-rate/${team.id}/*`)
                    return keys.length ? client.del(...keys) : 0
                })
            }
        })

        it('refuses every send while the push key is unset, even one signed with the email key', async () => {
            const unset = new ScopedServiceJwt(PosthogJwtAudience.WORKFLOWS_SEND_TRANSACTIONAL_PUSH, '')
            jest.replaceProperty(api['transactionalPush'] as any, 'transactionalPushJwt', unset)
            const hogFlow = await insertHogFlow(pushFlow())

            const res = await send(hogFlow.id, body, mintToken(hogFlow.id, {}, emailKey))

            expect(res.status).toEqual(503)
            expect(produced()).toEqual([])
        })

        it.each([
            ['a workflow that is turned off', 'draft', 'function_push', toRequestPerson, 1],
            ['a workflow that no longer only sends a push', 'active', 'function_email', toRequestPerson, 1],
            [
                'a push to a person the request does not name',
                'active',
                'function_push',
                { distinctId: { value: '{{ variables.target }}', templating: 'liquid' } },
                1,
            ],
            ['a push step without a recipient', 'active', 'function_push', {}, 1],
            [
                'a push step whose recipient is a literal in its templating mode',
                'active',
                'function_push',
                { distinctId: { value: '{event.distinct_id}', templating: 'liquid' } },
                1,
            ],
            ['a workflow with two push steps', 'active', 'function_push', toRequestPerson, 2],
            ['a push step the trigger does not lead to', 'active', 'function_push', toRequestPerson, 1, 'exit'],
            ['a push step that leads back to itself', 'active', 'function_push', toRequestPerson, 1, 'push', 'push'],
        ])(
            'refuses %s',
            async (_name, status, stepType, inputs, pushSteps, afterTrigger = 'push', afterPush = 'exit') => {
                const hogFlow = await insertHogFlow(
                    pushFlow(status as HogFlow['status'], stepType, inputs, pushSteps, afterTrigger, afterPush)
                )

                const res = await send(hogFlow.id)

                expect(res.status).toEqual(400)
                expect(res.body).toEqual({ error: 'not_sendable' })
                expect(produced()).toEqual([])
            }
        )

        it('refuses a send when the team is over its destinations quota', async () => {
            jest.spyOn(api['deps'].quotaLimiting, 'isTeamQuotaLimited').mockImplementation((_teamId, resource) =>
                Promise.resolve(resource === 'workflow_destinations_dispatched')
            )
            const hogFlow = await insertHogFlow(pushFlow())

            const res = await send(hogFlow.id)

            expect(res.status).toEqual(429)
            expect(res.body).toEqual({ error: 'quota_limited' })
            expect(produced()).toEqual([])
        })

        const claim = async (
            flowId: string,
            keyed: TransactionalPushRequest,
            runId: string,
            fingerprint = transactionalPushFingerprints(api['transactionalPush']['fingerprintSigner'], flowId, keyed)[0]
        ): Promise<void> => {
            const run = { id: runId } as CyclotronJobInvocation
            await api['transactionalPush']['hogflowQueue'].queueInvocationsIdempotently([
                { invocation: run, fingerprint },
            ])
        }

        it('answers a retry with the same key with the first send, and refuses the key for another request', async () => {
            const hogFlow = await insertHogFlow(pushFlow())
            const keyed = { ...body, idempotency_key: `key-${new UUIDT().toString()}` }

            const first = await send(hogFlow.id, keyed)
            const { fingerprint } = parseJSON(produced()[0].value!.toString())
            expect(fingerprint).toEqual(
                transactionalPushFingerprints(api['transactionalPush']['fingerprintSigner'], hogFlow.id, keyed)[0]
            )
            await claim(hogFlow.id, keyed, first.body.invocation_id)
            const retry = await send(hogFlow.id, keyed)
            const other = await send(hogFlow.id, { ...keyed, distinct_id: 'someone-else' })

            expect(first.status).toEqual(202)
            expect(retry.body).toEqual({ status: 'queued', invocation_id: first.body.invocation_id, replayed: true })
            expect(other.status).toEqual(422)
            expect(produced()).toHaveLength(1)
        })

        it('refuses a replayed token after Redis has forgotten its use', async () => {
            const hogFlow = await insertHogFlow(pushFlow())
            const tokenId = randomUUID()
            const token = mintToken(hogFlow.id, { jti: tokenId })
            const first = await send(hogFlow.id, body, token)
            await claim(hogFlow.id, body, first.body.invocation_id)
            await api['transactionalPush']['redis'].useClient({ name: 'test' }, (client) =>
                client.del(`@posthog/cdp/transactional-push-token/${tokenId}`)
            )

            const replay = await send(hogFlow.id, body, token)

            expect([first.status, replay.status]).toEqual([202, 401])
            expect(produced()).toHaveLength(1)
        })

        it('keeps one workflow from claiming the key another workflow sends with', async () => {
            const [flowA, flowB] = [await insertHogFlow(pushFlow()), await insertHogFlow(pushFlow())]
            const keyed = { ...body, idempotency_key: `key-${new UUIDT().toString()}` }
            const first = await send(flowA.id, keyed)
            await claim(flowA.id, keyed, first.body.invocation_id)

            const other = await send(flowB.id, keyed)

            expect(other.status).toEqual(202)
            expect(other.body.invocation_id).not.toEqual(first.body.invocation_id)
        })

        it('refuses a body over the limit in bytes before checking what it was signed for', async () => {
            const hogFlow = await insertHogFlow(pushFlow())
            // Under the limit in UTF-16 code units, over it in UTF-8 bytes. The token is for another body, so only the
            // size check answers 413.
            const payload = { ...body, variables: { order_id: '€'.repeat(500 * 1024) } }

            const res = await send(hogFlow.id, payload, mintToken(hogFlow.id))

            expect([res.status, res.body]).toEqual([413, { error: 'message_too_large' }])
        })

        it.each<[string, unknown[] | undefined, number]>([
            ['the channels the sender reviewed', [8, '7'], 202],
            ['no stated channels', undefined, 202],
            ['other channels than the step now sends through', [7], 409],
        ])('answers a send that states %s', async (_name, expectedChannels, status) => {
            const hogFlow = await insertHogFlow(
                pushFlow('active', 'function_push', { ...toRequestPerson, channels: { value: [7, 8] } })
            )

            const res = await send(hogFlow.id, { ...body, expected_channels: expectedChannels })

            expect(res.status).toEqual(status)
            if (status === 409) {
                expect(res.body).toEqual({ error: 'template_changed' })
                expect(produced()).toEqual([])
            }
        })

        it('refuses variables nested too deep to fingerprint as an invalid request', async () => {
            const hogFlow = await insertHogFlow(pushFlow())
            let nested: Record<string, unknown> = {}
            for (let i = 0; i < 5000; i++) {
                nested = { x: nested }
            }

            // The depth is checked before the token, so the token doesn't need to cover this body.
            const res = await send(hogFlow.id, { ...body, variables: nested }, mintToken(hogFlow.id))

            expect([res.status, res.body]).toEqual([400, { error: 'invalid_request' }])
            expect(produced()).toEqual([])
        })

        it('answers a retry of a send claimed with an older key with the first send', async () => {
            jest.replaceProperty(
                api['transactionalPush'] as any,
                'fingerprintSigner',
                new EncryptedFields(`${hub.CDP_SEALED_STATE_KEYS},22beef0022beef0022beef0022beef22`)
            )
            const hogFlow = await insertHogFlow(pushFlow())
            const keyed = { ...body, idempotency_key: `key-${new UUIDT().toString()}` }
            const first = await send(hogFlow.id, keyed)
            const older = transactionalPushFingerprints(
                api['transactionalPush']['fingerprintSigner'],
                hogFlow.id,
                keyed
            )[1]
            await claim(hogFlow.id, keyed, first.body.invocation_id, older)

            const retry = await send(hogFlow.id, keyed)

            expect(retry.body).toEqual({ status: 'queued', invocation_id: first.body.invocation_id, replayed: true })
        })

        it.each([
            ['too large for the intake topic once sealed', 1.2 * 1024 * 1024],
            ['too large to read before it is sealed', 2 * 1024 * 1024],
        ])('answers 413 for a push %s', async (_name, bytes) => {
            const hogFlow = await insertHogFlow(pushFlow())

            const res = await send(hogFlow.id, { ...body, variables: { order_id: 'x'.repeat(bytes) } })

            expect([res.status, res.body]).toEqual([413, { error: 'message_too_large' }])
            expect(produced()).toEqual([])
        })

        it('answers a retry with the first send after the workflow is turned off', async () => {
            const hogFlow = await insertHogFlow(pushFlow())
            const keyed = { ...body, idempotency_key: `key-${new UUIDT().toString()}` }
            const first = await send(hogFlow.id, keyed)
            await claim(hogFlow.id, keyed, first.body.invocation_id)
            jest.spyOn(api['hogFlowManager'], 'getHogFlowCheckingPrimaryOnMiss').mockResolvedValue({
                ...hogFlow,
                status: 'draft',
            })

            const retry = await send(hogFlow.id, keyed)
            const fresh = await send(hogFlow.id, { ...keyed, idempotency_key: 'another-key' })

            expect(retry.body).toEqual({ status: 'queued', invocation_id: first.body.invocation_id, replayed: true })
            expect(fresh.status).toEqual(400)
        })

        it('answers a failed team lookup as a server error, not as a missing team', async () => {
            const hogFlow = await insertHogFlow(pushFlow())
            jest.spyOn(api['deps'].teamManager, 'getTeam').mockRejectedValueOnce(new Error('connection timeout'))

            const res = await send(hogFlow.id)

            expect(res.status).toEqual(500)
            expect(res.body).toEqual({ error: 'internal_error' })
            expect(produced()).toEqual([])
        })

        it('produces a keyed push under its one run id when its claim lookup fails', async () => {
            const hogFlow = await insertHogFlow(pushFlow())
            const keyed = { ...body, idempotency_key: `key-${new UUIDT().toString()}` }
            jest.spyOn(api['transactionalPush']['hogflowQueue'], 'findIdempotencyKeys').mockRejectedValue(
                new Error('connection refused')
            )

            const first = await send(hogFlow.id, keyed)
            const retry = await send(hogFlow.id, keyed)

            expect([first.status, retry.status]).toEqual([202, 202])
            expect(produced().map(({ key }) => key)).toEqual([first.body.invocation_id, first.body.invocation_id])
        })

        it('answers 503 intake_unavailable when the broker refuses the run', async () => {
            produceOutput.mockRejectedValue(new Error('Broker: Not enough in-sync replicas'))
            const hogFlow = await insertHogFlow(pushFlow())

            const res = await send(hogFlow.id)

            expect(res.status).toEqual(503)
            expect(res.body).toEqual({ error: 'intake_unavailable' })
            expect(mockQueueInvocations).not.toHaveBeenCalled()
        })

        it.each([
            ['', true, 'refuses', 503, 0],
            [',,', true, 'refuses', 503, 0],
            ['', false, 'refuses', 503, 0],
            ['00feed0000feed0000feed0000feed00', true, 'produces', 202, 1],
        ])('with the seal keys %p and sensitive %p, %s the push', async (keys, isSensitive, _verb, status, count) => {
            api['config'].CDP_SEALED_STATE_KEYS = keys
            const hogFlow = await insertHogFlow(isSensitive ? sensitive(pushFlow()) : pushFlow())
            const keyed = { ...body, idempotency_key: `key-${new UUIDT().toString()}` }

            const res = await send(hogFlow.id, keyed)

            expect(res.status).toEqual(status)
            expect(produced()).toHaveLength(count)
            expect(mockQueueInvocations).not.toHaveBeenCalled()
        })

        it('produces nothing for a sensitive push whose seal key cannot encrypt', async () => {
            api['config'].CDP_SEALED_STATE_KEYS = 'too-short'
            const hogFlow = await insertHogFlow(sensitive(pushFlow()))

            const res = await send(hogFlow.id)

            expect(res.status).toBeGreaterThanOrEqual(500)
            expect(produced()).toEqual([])
        })

        it('answers a retry of a sensitive push as retryable, not as a reused key, while the seal key is missing', async () => {
            const hogFlow = await insertHogFlow(sensitive(pushFlow()))
            const keyed = { ...body, idempotency_key: `key-${new UUIDT().toString()}` }
            const first = await send(hogFlow.id, keyed)
            await claim(hogFlow.id, keyed, first.body.invocation_id)
            api['config'].CDP_SEALED_STATE_KEYS = ''

            const retry = await send(hogFlow.id, keyed)

            expect([retry.status, retry.body]).toEqual([503, { error: 'not_sealing' }])
        })
    })

    describe('transactional email attachment uploads', () => {
        const LARGE_DAILY_CAP = 50_000_000_000
        let store: S3AttachmentStore
        let redis: RedisV2
        let teamId: number
        let otherTeamId: number

        const mintUploadTokenAsTheDjangoRouteDoes = (
            forTeamId: number,
            claims: Record<string, string> = { kind: 'attachment_upload' },
            secret = 'local-dev-workflows-transactional-email-jwt'
        ) =>
            jwt.sign({ team_id: forTeamId, ...claims }, secret, {
                audience: 'posthog:workflows:send_transactional_email',
                expiresIn: '2m',
            })

        const requestUploads = (
            forTeamId: number,
            body: object,
            token = mintUploadTokenAsTheDjangoRouteDoes(forTeamId)
        ) =>
            supertest(app)
                .post(`/api/projects/${forTeamId}/transactional_email/attachments/uploads`)
                .set({ Authorization: `Bearer ${token}` })
                .send(body)

        type TestFile = { bytes: Buffer; sha256: string }
        const fileOf = (bytes: Buffer): TestFile => ({
            bytes,
            sha256: createHash('sha256').update(bytes).digest('hex'),
        })
        const pdf = (): TestFile => fileOf(Buffer.from(`%PDF-1.4 ${randomBytes(16).toString('hex')}`))
        const asked = (...files: TestFile[]) => ({
            files: files.map((f) => ({ sha256: f.sha256, size: f.bytes.length, content_type: 'application/pdf' })),
        })
        const sized = (...sizes: number[]) => ({
            files: sizes.map((size) => ({ sha256: randomBytes(32).toString('hex'), size })),
        })

        const uploadsFor = (
            teams: string,
            {
                maxBytesPerTeamDay = LARGE_DAILY_CAP,
                attachmentStore = store as S3AttachmentStore | null,
                counter = redis as RedisV2 | null,
            } = {}
        ): AttachmentUploads => new AttachmentUploads(attachmentStore, counter, { teams, maxBytesPerTeamDay })

        const putBytesWithoutSignedContentLength = async (slot: Record<string, any>, body: Buffer): Promise<number> =>
            (
                await globalThis.fetch(slot.url, {
                    method: slot.method,
                    headers: Object.fromEntries(
                        Object.entries(slot.headers as Record<string, string>).filter(
                            ([name]) => name.toLowerCase() !== 'content-length'
                        )
                    ),
                    body: new Uint8Array(body),
                })
            ).status
        const statusesOf = (res: supertest.Response): string[] =>
            res.body.files.map((f: { status: string }) => f.status)

        beforeAll(() => {
            store = buildAttachmentStore({
                ...getDefaultCdpConfig(),
                CDP_EMAIL_ATTACHMENTS_S3_PREFIX: `attachments-api-test/${Date.now()}`,
            })!
            redis = createEmailAttachmentsValkeyPool(hub)!
        })

        beforeEach(async () => {
            teamId = await createTeam(hub.postgres, team.organization_id)
            otherTeamId = await createTeam(hub.postgres, team.organization_id)
            api['transactionalEmail']['attachmentUploads'] = uploadsFor(`${teamId},${otherTeamId}`)
        })

        afterAll(() => {
            store.s3.destroy()
        })

        it.each([
            ['stores a file sent as declared, then answers present for it', (f: TestFile) => asked(f), true],
            [
                'refuses a file sent under the hash of other bytes of its size, and keeps answering upload',
                (f: TestFile) => asked(fileOf(Buffer.from(f.bytes).fill(0x41, f.bytes.length - 1))),
                false,
            ],
            [
                'refuses a file sent under a size it did not declare, and keeps answering upload',
                (f: TestFile) => ({ files: [{ sha256: f.sha256, size: f.bytes.length + 1 }] }),
                false,
            ],
        ])('%s', async (_name, declare, stored) => {
            const f = pdf()
            const declared = declare(f)

            const first = await requestUploads(teamId, declared)
            expect(first.status).toBe(200)
            expect(first.body.files).toEqual([
                expect.objectContaining({ sha256: declared.files[0].sha256, status: 'upload' }),
            ])
            expect(Date.parse(first.body.files[0].url_expires_at)).toBeGreaterThan(Date.now())

            const putStatus = await putBytesWithoutSignedContentLength(first.body.files[0], f.bytes)
            const again = await requestUploads(teamId, declared)

            expect(again.status).toBe(200)
            if (stored) {
                expect(putStatus).toBe(200)
                expect(again.body.files).toEqual([
                    { sha256: f.sha256, status: 'present', expires_at: expect.any(String) },
                ])
                expect(Date.parse(again.body.files[0].expires_at)).toBeGreaterThan(Date.now())
            } else {
                expect(putStatus).toBeGreaterThanOrEqual(400)
                expect(statusesOf(again)).toEqual(['upload'])
            }
        })

        it("answers upload to another team for a file only this team stored, and stores that team's own copy", async () => {
            const f = pdf()
            const [slot] = (await requestUploads(teamId, asked(f))).body.files
            expect(await putBytesWithoutSignedContentLength(slot, f.bytes)).toBe(200)

            const other = await requestUploads(otherTeamId, asked(f))

            expect(other.status).toBe(200)
            expect(statusesOf(other)).toEqual(['upload'])
            expect(await putBytesWithoutSignedContentLength(other.body.files[0], f.bytes)).toBe(200)
            expect(statusesOf(await requestUploads(otherTeamId, asked(f)))).toEqual(['present'])
        })

        it('refuses a team that is not on the allowlist before reading its files', async () => {
            const offTheList = await createTeam(hub.postgres, team.organization_id)

            const res = await requestUploads(offTheList, { files: [] })

            expect(res.status).toBe(400)
            expect(res.body).toEqual({ error: 'field_not_accepted' })
        })

        it.each([
            ['no files', { files: [] }],
            ['more than 10 files', sized(...Array(11).fill(1))],
            ['a hash that is not 64 lowercase hex characters', { files: [{ sha256: 'A'.repeat(64), size: 1 }] }],
            ['a size of zero', sized(0)],
            ['a size that is not a whole number', sized(1.5)],
            [
                'one hash listed with two sizes',
                { files: [1_000_000, 1].map((size) => ({ sha256: 'a'.repeat(64), size })) },
            ],
        ])('refuses a request with %s', async (_name, body) => {
            const res = await requestUploads(teamId, body)

            expect(res.status).toBe(400)
            expect(res.body.error).toBe('invalid_request')
        })

        const LARGEST_FILE_IN_ONE_MESSAGE = 29_182_875
        it.each([
            ['one file at the largest size that fits', [LARGEST_FILE_IN_ONE_MESSAGE], null],
            ['one file a byte over it', [LARGEST_FILE_IN_ONE_MESSAGE + 1], 0],
            ['two files that only fit apart', [10_000_000, 20_000_000], 1],
        ])('answers %s', async (_name, sizes, largestIndex) => {
            const body = sized(...sizes)

            const res = await requestUploads(teamId, body)

            if (largestIndex === null) {
                expect(res.status).toBe(200)
                expect(res.body.files).toEqual([expect.objectContaining({ status: 'upload' })])
            } else {
                expect(res.status).toBe(400)
                expect(res.body).toEqual({
                    error: 'message_too_large',
                    sha256: body.files[largestIndex].sha256,
                    message_bytes: expect.any(Number),
                    max_message_bytes: 40_000_000,
                })
                expect(res.body.message_bytes).toBeGreaterThan(40_000_000)
            }
        })

        it.each([
            ['a code send token', () => mintUploadTokenAsTheDjangoRouteDoes(teamId, { kind: 'code_send' })],
            ['a template send token', () => mintUploadTokenAsTheDjangoRouteDoes(teamId, {})],
            ["another team's token", () => mintUploadTokenAsTheDjangoRouteDoes(otherTeamId)],
            [
                'a token signed with another key',
                () => mintUploadTokenAsTheDjangoRouteDoes(teamId, undefined, 'wrong-key'),
            ],
        ])('refuses %s', async (_name, token) => {
            const res = await requestUploads(teamId, asked(pdf()), token())

            expect(res.status).toBe(401)
        })

        it.each([
            ['answers upload with the upload budget Valkey as its counter', true, 200],
            ['answers delivery_unavailable without the upload budget Valkey', false, 503],
        ])('on a cdp-api built from its settings, %s', async (_name, withValkey, status) => {
            const builtApi = new CdpApi(
                { ...hub, CDP_EMAIL_ATTACHMENTS_TEAMS: `${teamId}` },
                { ...cdpDeps, emailAttachmentsValkey: withValkey ? createEmailAttachmentsValkeyPool(hub) : null },
                { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() }
            )
            const builtApp = setupExpressApp()
            builtApp.use('/', builtApi.router())
            const builtServer = builtApp.listen(0, () => {})

            try {
                const res = await supertest(builtApp)
                    .post(`/api/projects/${teamId}/transactional_email/attachments/uploads`)
                    .set({ Authorization: `Bearer ${mintUploadTokenAsTheDjangoRouteDoes(teamId)}` })
                    .send(asked(pdf()))

                expect(res.status).toBe(status)
            } finally {
                builtServer.close()
            }
        })

        it('lets a request that fits through while larger requests at the same time are refused', async () => {
            const uploads = uploadsFor(`${teamId}`, { maxBytesPerTeamDay: 100 })
            const request = (size: number) => uploads.prepare(teamId, sized(size))
            expect((await request(90)).status).toBe(200)

            const answers = await Promise.all([
                ...Array.from({ length: 25 }, () => request(20)),
                request(5),
                ...Array.from({ length: 25 }, () => request(20)),
            ])

            expect(answers.map((answer) => answer.status)).toEqual([
                ...Array(25).fill(429),
                200,
                ...Array(25).fill(429),
            ])
        })

        it('refuses a team past its daily upload bytes, not another team, and counts neither present files nor refused requests', async () => {
            api['transactionalEmail']['attachmentUploads'] = uploadsFor(`${teamId},${otherTeamId}`, {
                maxBytesPerTeamDay: 100,
            })
            const stored = pdf()
            const [slot] = (await requestUploads(teamId, asked(stored))).body.files
            expect(await putBytesWithoutSignedContentLength(slot, stored.bytes)).toBe(200)

            const presentAgain = await requestUploads(teamId, asked(stored, pdf()))
            const overTheCap = await requestUploads(teamId, asked(pdf(), pdf()))
            const smallAfterRefusal = await requestUploads(teamId, asked(fileOf(Buffer.from('ten bytes!'))))
            const otherTeam = await requestUploads(otherTeamId, asked(pdf(), pdf()))

            expect(presentAgain.status).toBe(200)
            expect(presentAgain.body.files.map((f: { status: string }) => f.status)).toEqual(['present', 'upload'])
            expect(overTheCap.status).toBe(429)
            expect(overTheCap.body).toEqual({ error: 'upload_quota_exceeded', max_bytes_per_day: 100 })
            expect(smallAfterRefusal.status).toBe(200)
            expect(otherTeam.status).toBe(200)
        })

        it.each([
            ['no attachment store is configured', () => uploadsFor(`${teamId}`, { attachmentStore: null })],
            [
                'the attachment store does not answer',
                () =>
                    uploadsFor(`${teamId}`, {
                        attachmentStore: buildAttachmentStore({
                            ...getDefaultCdpConfig(),
                            CDP_EMAIL_ATTACHMENTS_S3_ENDPOINT: 'http://127.0.0.1:9',
                            CDP_EMAIL_ATTACHMENTS_S3_TIMEOUT_MS: 1_000,
                        }),
                    }),
            ],
            ['no upload counter is configured', () => uploadsFor(`${teamId}`, { counter: null })],
            [
                'the upload counter does not answer',
                () =>
                    uploadsFor(`${teamId}`, {
                        counter: createEmailAttachmentsValkeyPool({
                            ...hub,
                            CDP_EMAIL_ATTACHMENTS_VALKEY_HOST: '127.0.0.1',
                            CDP_EMAIL_ATTACHMENTS_VALKEY_PORT: 9,
                        }),
                    }),
            ],
        ])('answers 503 delivery_unavailable when %s', async (_name, uploads) => {
            api['transactionalEmail']['attachmentUploads'] = uploads()

            const res = await requestUploads(teamId, asked(pdf()))

            expect(res.status).toBe(503)
            expect(res.body).toEqual({ error: 'delivery_unavailable' })
        })
    })
})
