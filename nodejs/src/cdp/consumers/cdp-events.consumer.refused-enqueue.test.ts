import '../../../tests/helpers/mocks/consumer.mock'
import { createMockJobQueue } from '../../../tests/helpers/mocks/job-queue.mock'

import { randomUUID } from 'crypto'
import { Pool } from 'pg'

import { HogFlow } from '~/cdp/schema/hogflow'
import { defaultConfig } from '~/common/config/config'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { delay } from '~/common/utils/utils'

import { createCdpConsumerDeps } from '../../../tests/helpers/cdp'
import { createTestTeamFixture, updateOrganizationAvailableFeatures } from '../../../tests/helpers/sql'
import { PgFaults, PgProxy, startPgProxy } from '../../../tests/scenarios/provider-edge/postgres'
import { Hub, RawClickHouseEvent, Team } from '../../types'
import { FixtureHogFlowBuilder } from '../_tests/builders/hogflow.builder'
import { HOG_EXAMPLES, HOG_FILTERS_EXAMPLES, HOG_FLOW_MASK_EXAMPLES, HOG_INPUTS_EXAMPLES } from '../_tests/examples'
import { createIncomingEvent, createKafkaMessage, insertHogFunction } from '../_tests/fixtures'
import { insertHogFlow } from '../_tests/fixtures-hogflows'
import { CyclotronJobQueuePostgresV2 } from '../services/job-queue/job-queue-postgres-v2'
import { CdpEventsConsumer } from './cdp-events.consumer'

jest.setTimeout(20_000)

const CYCLOTRON_TABLES = ['cyclotron_jobs', 'cyclotron_email_team_seq', 'conversion_watchers']
const UNDEFINED_TABLE = '42P01'
const FIRST_RETRY_WINDOW_MS = 500
const LOST_REPLY = { message: 'Connection terminated unexpectedly' }

type EdgePlan = { refuses: (enqueue: number) => boolean; lostCommitReplies: number }

describe('CdpEventsConsumer when Cyclotron refuses an enqueue', () => {
    let hub: Hub
    let team: Team
    let admin: Pool
    let schema: string
    let edge: PgProxy
    let plan: EdgePlan
    let enqueuesSeen: number
    let processor: CdpEventsConsumer | undefined
    let onRefusalAnswered: () => void
    let committedRepliesDropped: number

    const faults: PgFaults = {
        refusePg: () => (plan.refuses(enqueuesSeen++) ? randomUUID().replace(/-/g, '') : undefined),
        pgRefusalAnswered: () => onRefusalAnswered(),
        losePgCommitReply: () => {
            if (committedRepliesDropped >= plan.lostCommitReplies) {
                return false
            }
            committedRepliesDropped++
            return true
        },
    }

    const schemaUrl = (): string => {
        const url = new URL(defaultConfig.CYCLOTRON_NODE_DATABASE_URL!)
        url.searchParams.set('options', `-c search_path=${schema},public`)
        return url.toString()
    }

    beforeEach(async () => {
        hub = await createHub()
        const fixture = await createTestTeamFixture(hub.postgres)
        team = fixture.team
        await updateOrganizationAvailableFeatures(hub.postgres, fixture.organizationId, [
            { key: 'data_pipelines', name: 'Data Pipelines' },
        ])

        admin = new Pool({ connectionString: defaultConfig.CYCLOTRON_NODE_DATABASE_URL })
        schema = `refused_enqueue_${randomUUID().replace(/-/g, '')}`
        await admin.query(`CREATE SCHEMA ${schema}`)
        for (const table of CYCLOTRON_TABLES) {
            await admin.query(`CREATE TABLE ${schema}.${table} (LIKE public.${table} INCLUDING ALL)`)
        }

        plan = { refuses: () => false, lostCommitReplies: 0 }
        enqueuesSeen = 0
        onRefusalAnswered = () => {}
        committedRepliesDropped = 0
        edge = await startPgProxy(schemaUrl(), faults)
    })

    afterEach(async () => {
        await processor?.stop()
        processor = undefined
        await edge.close()
        await admin.query(`DROP SCHEMA ${schema} CASCADE`)
        await admin.end()
        await closeHub(hub)
    })

    const startConsumer = async ({
        chunkSize,
        retryBudgetMs,
        hogQueue = createMockJobQueue(),
    }: {
        chunkSize: number
        retryBudgetMs: number
        hogQueue?: ReturnType<typeof createMockJobQueue>
    }) => {
        const config = {
            ...hub,
            CYCLOTRON_NODE_DATABASE_URL: edge.url,
            CDP_CYCLOTRON_INSERT_MAX_BATCH_SIZE: chunkSize,
            CDP_CYCLOTRON_INSERT_PARALLEL_BATCHES: true,
            CDP_EVENTS_ENQUEUE_RETRY_BUDGET_MS: retryBudgetMs,
        }
        processor = new CdpEventsConsumer(config, createCdpConsumerDeps(hub), {
            hogQueue,
            hogflowQueue: new CyclotronJobQueuePostgresV2(10, config),
        })
        await processor.start()
        return processor
    }

    const insertEventFlow = (masking?: HogFlow['trigger_masking']) =>
        insertHogFlow(
            hub.postgres,
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withSimpleWorkflow({
                    trigger: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                })
                .withTriggerMasking(masking)
                .build()
        )

    const eventsOfDistinctPeople = (count: number): RawClickHouseEvent[] =>
        Array.from({ length: count }, () => createIncomingEvent(team.id, { person_id: randomUUID() }))

    const queueBatch = async (consumer: CdpEventsConsumer, events: RawClickHouseEvent[]) => {
        const globals = await consumer._parseKafkaBatch(
            events.map((event, offset) => createKafkaMessage(event, { offset }))
        )
        const { backgroundTask, invocations } = await consumer.processBatch(globals)
        const failure = await backgroundTask.then(
            () => null,
            (error: unknown) => error
        )
        return { globals, invocations, failure }
    }

    const queuedJobIds = async (): Promise<string[]> => {
        const { rows } = await admin.query<{ id: string }>(
            `SELECT id FROM ${schema}.cyclotron_jobs WHERE team_id = $1 ORDER BY id`,
            [team.id]
        )
        return rows.map((row) => row.id)
    }

    it.each([
        {
            name: 'a refused enqueue',
            events: 1,
            chunkSize: 100,
            edge: { refuses: (enqueue: number) => enqueue === 0, lostCommitReplies: 0 },
        },
        {
            name: 'a refused chunk of a batch whose other chunk committed',
            events: 4,
            chunkSize: 2,
            edge: { refuses: (enqueue: number) => enqueue === 1, lostCommitReplies: 0 },
        },
    ])('queues each run exactly once after $name', async ({ events, chunkSize, edge: edgePlan }) => {
        await insertEventFlow()
        const consumer = await startConsumer({ chunkSize, retryBudgetMs: 5_000 })
        plan = edgePlan

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(events))

        expect(batch.failure).toBeNull()
        expect(batch.invocations).toHaveLength(events)
        expect(await queuedJobIds()).toEqual(batch.invocations.map((invocation) => invocation.id).sort())
    })

    it('fails the batch at once, as without the retry, after an enqueue that committed but lost its reply', async () => {
        await insertEventFlow()
        const consumer = await startConsumer({ chunkSize: 100, retryBudgetMs: 5_000 })
        plan = { refuses: () => false, lostCommitReplies: 1 }

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(2))

        expect(batch.failure).toMatchObject(LOST_REPLY)
        expect(committedRepliesDropped).toBe(1)
        expect(enqueuesSeen).toBe(1)
        expect(await queuedJobIds()).toEqual(batch.invocations.map((invocation) => invocation.id).sort())
    })

    it.each([
        {
            name: 'at once with the retry off',
            retryBudgetMs: 0,
            refuses: (enqueue: number) => enqueue === 0,
            retried: false,
        },
        {
            name: 'once the retry budget runs out',
            retryBudgetMs: 300,
            refuses: () => true,
            retried: true,
        },
    ])('fails the batch $name and queues nothing', async ({ retryBudgetMs, refuses, retried }) => {
        await insertEventFlow()
        const consumer = await startConsumer({ chunkSize: 100, retryBudgetMs })
        plan = { refuses, lostCommitReplies: 0 }

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(1))

        expect(batch.failure).toMatchObject({ code: UNDEFINED_TABLE })
        expect(enqueuesSeen > 1).toBe(retried)
        expect(await queuedJobIds()).toEqual([])
    })

    it('fails the batch once its retries run out, without waiting for a destination enqueue still in flight', async () => {
        await insertEventFlow()
        await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
        })
        let destinationEnqueued = false
        let settleDestinationEnqueue = (): void => {}
        const hogQueue = createMockJobQueue()
        hogQueue.queueInvocations.mockImplementation((invocations) => {
            if (invocations.length === 0) {
                return Promise.resolve()
            }
            destinationEnqueued = true
            return new Promise<void>((resolve) => {
                settleDestinationEnqueue = resolve
            })
        })
        const consumer = await startConsumer({ chunkSize: 100, retryBudgetMs: 300, hogQueue })
        plan = { refuses: () => true, lostCommitReplies: 0 }

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(1))

        expect(destinationEnqueued).toBe(true)
        expect(batch.failure).toMatchObject({ code: UNDEFINED_TABLE })
        settleDestinationEnqueue()
    })

    it('stops retrying in a later batch once an earlier batch of the consumer failed', async () => {
        await insertEventFlow()
        await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
        })
        const refusalAnswered = new Promise<void>((resolve) => {
            onRefusalAnswered = resolve
        })
        const hogQueue = createMockJobQueue()
        hogQueue.queueInvocations.mockImplementationOnce(async () => {
            await refusalAnswered
            throw new Error('hog queue down')
        })
        const consumer = await startConsumer({ chunkSize: 100, retryBudgetMs: 5_000, hogQueue })
        plan = { refuses: (enqueue) => enqueue === 0, lostCommitReplies: 0 }
        const earlier = await queueBatch(consumer, eventsOfDistinctPeople(1))
        expect(earlier.failure).toBeInstanceOf(Error)
        plan = { refuses: () => true, lostCommitReplies: 0 }

        const later = await queueBatch(consumer, eventsOfDistinctPeople(1))

        expect(later.failure).toMatchObject({ code: UNDEFINED_TABLE })
        expect(enqueuesSeen).toBe(2)
    })

    it('stops retrying an enqueue once a destination enqueue of the batch fails after the first refusal', async () => {
        await insertEventFlow()
        await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
        })
        const refusalAnswered = new Promise<void>((resolve) => {
            onRefusalAnswered = resolve
        })
        const hogQueue = createMockJobQueue()
        hogQueue.queueInvocations.mockImplementation(async (invocations) => {
            if (invocations.length === 0) {
                return
            }
            await refusalAnswered
            throw new Error('hog queue down')
        })
        const consumer = await startConsumer({ chunkSize: 100, retryBudgetMs: 5_000, hogQueue })
        plan = { refuses: (enqueue) => enqueue === 0, lostCommitReplies: 0 }

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(1))
        await delay(FIRST_RETRY_WINDOW_MS)

        expect(batch.failure).toBeInstanceOf(Error)
        expect(enqueuesSeen).toBe(1)
        expect(await queuedJobIds()).toEqual([])
    })

    it.each([
        {
            name: 'one chunk committed',
            chunkSize: 1,
            refuses: (enqueue: number) => enqueue > 0,
            lostCommitReplies: 0,
            failure: { code: UNDEFINED_TABLE },
            committed: 1,
        },
        {
            name: 'the batch committed but lost its reply',
            chunkSize: 2,
            refuses: () => false,
            lostCommitReplies: 1,
            failure: LOST_REPLY,
            committed: 2,
        },
    ])(
        'lets a replay run the masked runs that were never queued, and only those, after $name',
        async ({ chunkSize, refuses, lostCommitReplies, failure, committed }) => {
            await insertEventFlow(HOG_FLOW_MASK_EXAMPLES.oncePerTimePeriod.trigger_masking)
            const consumer = await startConsumer({ chunkSize, retryBudgetMs: 2_000 })
            plan = { refuses, lostCommitReplies }
            const events = eventsOfDistinctPeople(2)

            const batch = await queueBatch(consumer, events)
            expect(batch.failure).toMatchObject(failure)
            const queued = await queuedJobIds()
            expect(queued).toHaveLength(committed)
            expect(committedRepliesDropped).toBe(lostCommitReplies)

            plan = { refuses: () => false, lostCommitReplies: 0 }
            const replay = await queueBatch(consumer, events)

            const neverQueued = batch.invocations.filter((invocation) => !queued.includes(invocation.id))
            expect(replay.failure).toBeNull()
            expect(replay.invocations.map((invocation) => invocation.state?.event.uuid)).toEqual(
                neverQueued.map((invocation) => invocation.state?.event.uuid)
            )
            expect(await queuedJobIds()).toHaveLength(events.length)
        }
    )

    it.each(['CONSUMER_REBALANCE_TIMEOUT_MS', 'CONSUMER_BACKGROUND_TASK_TIMEOUT_MS'])(
        'refuses to start with a retry budget that is not below %s',
        (limit) => {
            const limits = {
                CONSUMER_REBALANCE_TIMEOUT_MS: 60_000,
                CONSUMER_BACKGROUND_TASK_TIMEOUT_MS: 60_000,
                [limit]: 10_000,
            }
            expect(
                () =>
                    new CdpEventsConsumer(
                        { ...hub, ...limits, CDP_EVENTS_ENQUEUE_RETRY_BUDGET_MS: 10_000 },
                        createCdpConsumerDeps(hub),
                        { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() }
                    )
            ).toThrow(limit)
        }
    )

    it('starts with the retry off whatever the limits are', () => {
        expect(
            () =>
                new CdpEventsConsumer(
                    {
                        ...hub,
                        CONSUMER_REBALANCE_TIMEOUT_MS: 0,
                        CONSUMER_BACKGROUND_TASK_TIMEOUT_MS: 0,
                        CDP_EVENTS_ENQUEUE_RETRY_BUDGET_MS: 0,
                    },
                    createCdpConsumerDeps(hub),
                    { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() }
                )
        ).not.toThrow()
    })
})
