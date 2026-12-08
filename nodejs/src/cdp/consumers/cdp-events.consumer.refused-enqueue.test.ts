import '../../../tests/helpers/mocks/consumer.mock'
import { createMockJobQueue } from '../../../tests/helpers/mocks/job-queue.mock'

import { randomUUID } from 'crypto'
import { Pool } from 'pg'

import { HogFlow } from '~/cdp/schema/hogflow'
import { defaultConfig } from '~/common/config/config'
import { KafkaConsumerInterface } from '~/common/kafka/consumer'
import { DependencyUnavailableError } from '~/common/utils/db/error'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { waitForExpect } from '~/tests/helpers/expectations'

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
const LOST_REPLY = { message: 'Connection terminated unexpectedly' }
const LONG_BUDGET_MS = 5_000
const SHORT_BUDGET_MS = 1_000

type EdgePlan = { refuses: (enqueue: number) => boolean; lostCommitReplies: number; unknownCommitReplies?: number }

describe('CdpEventsConsumer when Cyclotron refuses a workflow enqueue', () => {
    let hub: Hub
    let team: Team
    let admin: Pool
    let schema: string
    let edge: PgProxy
    let plan: EdgePlan
    let enqueuesSeen: number
    let refusalsAnswered: number
    let onRefusalAnswered: (refusals: number) => void
    let committedRepliesDropped: number
    let committedRepliesUnknown: number
    let processor: CdpEventsConsumer | undefined

    const faults: PgFaults = {
        refusePg: () => (plan.refuses(enqueuesSeen++) ? randomUUID().replace(/-/g, '') : undefined),
        pgRefusalAnswered: () => onRefusalAnswered(++refusalsAnswered),
        losePgCommitReply: () => {
            if (committedRepliesDropped >= plan.lostCommitReplies) {
                return false
            }
            committedRepliesDropped++
            return true
        },
        answerPgCommitUnknown: () => {
            if (committedRepliesUnknown >= (plan.unknownCommitReplies ?? 0)) {
                return false
            }
            committedRepliesUnknown++
            return true
        },
        pgWriterDown: () => false,
    }

    const schemaUrl = (): string => {
        const url = new URL(defaultConfig.CYCLOTRON_NODE_DATABASE_URL!)
        url.searchParams.set('options', `-c search_path=${schema},public`)
        return url.toString()
    }

    const createTeamWithPipelines = async (): Promise<Team> => {
        const fixture = await createTestTeamFixture(hub.postgres)
        await updateOrganizationAvailableFeatures(hub.postgres, fixture.organizationId, [
            { key: 'data_pipelines', name: 'Data Pipelines' },
        ])
        return fixture.team
    }

    beforeEach(async () => {
        hub = await createHub()
        team = await createTeamWithPipelines()

        admin = new Pool({ connectionString: defaultConfig.CYCLOTRON_NODE_DATABASE_URL })
        schema = `refused_enqueue_${randomUUID().replace(/-/g, '')}`
        await admin.query(`CREATE SCHEMA ${schema}`)
        for (const table of CYCLOTRON_TABLES) {
            await admin.query(`CREATE TABLE ${schema}.${table} (LIKE public.${table} INCLUDING ALL)`)
        }

        plan = { refuses: () => false, lostCommitReplies: 0 }
        enqueuesSeen = 0
        refusalsAnswered = 0
        onRefusalAnswered = () => {}
        committedRepliesDropped = 0
        committedRepliesUnknown = 0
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
        chunkSize = 100,
        retryBudgetMs,
        hogQueue = createMockJobQueue(),
    }: {
        chunkSize?: number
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

    const kafkaConsumerOf = (consumer: CdpEventsConsumer): jest.Mocked<KafkaConsumerInterface> =>
        consumer['kafkaConsumer'] as jest.Mocked<KafkaConsumerInterface>

    const batchHandlerOf = (consumer: CdpEventsConsumer): Parameters<KafkaConsumerInterface['connect']>[0] =>
        kafkaConsumerOf(consumer).connect.mock.calls[0][0]

    const hogQueueFailingOnceOpened = () => {
        let open = (): void => {}
        const opened = new Promise<void>((resolve) => {
            open = resolve
        })
        const hogQueue = createMockJobQueue()
        let failed = false
        hogQueue.queueInvocations.mockImplementation(async (invocations) => {
            if (invocations.length === 0 || failed) {
                return
            }
            await opened
            failed = true
            throw new Error('destination queue down')
        })
        return { hogQueue, open }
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

    const insertDestination = (teamId: number) =>
        insertHogFunction(hub.postgres, teamId, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
        })

    const eventsOfDistinctPeople = (count: number, teamId = team.id): RawClickHouseEvent[] =>
        Array.from({ length: count }, () => createIncomingEvent(teamId, { person_id: randomUUID() }))

    const startBatch = async (consumer: CdpEventsConsumer, events: RawClickHouseEvent[]) => {
        const globals = await consumer._parseKafkaBatch(
            events.map((event, offset) => createKafkaMessage(event, { offset }))
        )
        const { backgroundTask, invocations } = await consumer.processBatch(globals)
        const failure = backgroundTask.then(
            () => null,
            (error: unknown) => error
        )
        return { invocations, failure }
    }

    const queueBatch = async (consumer: CdpEventsConsumer, events: RawClickHouseEvent[]) => {
        const { invocations, failure } = await startBatch(consumer, events)
        return { invocations, failure: await failure }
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
            retryBudgetMs: LONG_BUDGET_MS,
            refuses: (enqueue: number) => enqueue === 0,
        },
        {
            name: 'a refused chunk of a batch whose other chunks committed',
            events: 6,
            chunkSize: 2,
            retryBudgetMs: LONG_BUDGET_MS,
            refuses: (enqueue: number) => enqueue === 1,
        },
    ])('queues each run exactly once after $name', async ({ events, chunkSize, retryBudgetMs, refuses }) => {
        await insertEventFlow()
        const consumer = await startConsumer({ chunkSize, retryBudgetMs })
        plan = { refuses, lostCommitReplies: 0 }

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(events))

        expect(batch.failure).toBeNull()
        expect(batch.invocations).toHaveLength(events)
        expect(await queuedJobIds()).toEqual(batch.invocations.map((invocation) => invocation.id).sort())
    })

    it.each([
        { name: 'at once with the retry off', retryBudgetMs: 0, retried: false },
        { name: 'once the retry budget runs out', retryBudgetMs: SHORT_BUDGET_MS, retried: true },
    ])('fails the batch $name and queues nothing', async ({ retryBudgetMs, retried }) => {
        await insertEventFlow()
        const consumer = await startConsumer({ retryBudgetMs })
        plan = { refuses: () => true, lostCommitReplies: 0 }

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(1))

        expect(batch.failure).toMatchObject({ code: UNDEFINED_TABLE })
        expect(enqueuesSeen > 1).toBe(retried)
        expect(await queuedJobIds()).toEqual([])
    })

    it('fails the batch at once, as without the retry, after an enqueue that committed but lost its reply', async () => {
        await insertEventFlow()
        const consumer = await startConsumer({ retryBudgetMs: LONG_BUDGET_MS })
        plan = { refuses: () => false, lostCommitReplies: 1 }

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(2))

        expect(batch.failure).toMatchObject(LOST_REPLY)
        expect(enqueuesSeen).toBe(1)
        expect(await queuedJobIds()).toEqual(batch.invocations.map((invocation) => invocation.id).sort())
    })

    it('keeps the claim of an enqueue that committed but answered an unknown outcome, so the replay masks its run', async () => {
        await insertEventFlow(HOG_FLOW_MASK_EXAMPLES.oncePerTimePeriod.trigger_masking)
        const consumer = await startConsumer({ retryBudgetMs: LONG_BUDGET_MS })
        plan = { refuses: () => false, lostCommitReplies: 0, unknownCommitReplies: 1 }
        const events = eventsOfDistinctPeople(1)

        const batch = await queueBatch(consumer, events)

        expect(batch.failure).toMatchObject({ code: '23505' })
        expect(enqueuesSeen).toBe(2)
        const queued = await queuedJobIds()
        expect(queued).toEqual(batch.invocations.map((invocation) => invocation.id))

        const replay = await queueBatch(consumer, events)

        expect(replay.failure).toBeNull()
        expect(replay.invocations).toEqual([])
        expect(await queuedJobIds()).toEqual(queued)
    })

    it.each([
        {
            name: 'the Kafka consumer has failed',
            retryBudgetMs: LONG_BUDGET_MS,
            atRefusal: 2,
            failure: { code: UNDEFINED_TABLE },
            stop: (consumer: CdpEventsConsumer) => kafkaConsumerOf(consumer).hasFailed.mockReturnValue(true),
        },
        {
            name: 'a later batch failed before it queued anything',
            retryBudgetMs: LONG_BUDGET_MS,
            atRefusal: 2,
            failure: { message: 'unreadable batch' },
            stop: (consumer: CdpEventsConsumer) => {
                jest.spyOn(consumer, '_parseKafkaBatch').mockRejectedValueOnce(new Error('unreadable batch'))
                void Promise.resolve(batchHandlerOf(consumer)([])).catch(() => {})
            },
        },
        {
            name: 'a later batch failed on a dependency the Kafka consumer does not hold for',
            retryBudgetMs: LONG_BUDGET_MS,
            atRefusal: 2,
            failure: { message: 'Postgres is down' },
            stop: (consumer: CdpEventsConsumer) => {
                kafkaConsumerOf(consumer).holdsBatchOnDependencyError.mockReturnValue(false)
                jest.spyOn(consumer, '_parseKafkaBatch').mockRejectedValueOnce(
                    new DependencyUnavailableError('Postgres is down', 'Postgres', new Error('down'))
                )
                void Promise.resolve(batchHandlerOf(consumer)([])).catch(() => {})
            },
        },
        {
            name: 'the consumer is stopping',
            retryBudgetMs: LONG_BUDGET_MS,
            atRefusal: 2,
            failure: { code: UNDEFINED_TABLE },
            stop: (consumer: CdpEventsConsumer) => {
                processor = undefined
                return consumer.stop()
            },
        },
    ])('stops retrying once $name', async ({ retryBudgetMs, atRefusal, failure, stop }) => {
        await insertEventFlow()
        const consumer = await startConsumer({ retryBudgetMs })
        plan = { refuses: () => true, lostCommitReplies: 0 }
        let stopping: unknown
        onRefusalAnswered = (refusals) => {
            if (refusals === atRefusal) {
                stopping = stop(consumer)
            }
        }

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(1))
        await stopping

        expect(batch.failure).toMatchObject(failure)
        expect(enqueuesSeen).toBe(atRefusal)
    })

    it('lets an enqueue still in flight when the consumer stops finish', async () => {
        await insertEventFlow()
        const consumer = await startConsumer({ retryBudgetMs: LONG_BUDGET_MS })
        let stopping: Promise<void> | undefined
        plan = {
            refuses: () => {
                processor = undefined
                stopping ??= consumer.stop()
                return false
            },
            lostCommitReplies: 0,
        }

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(1))
        await stopping

        expect(batch.failure).toBeNull()
        expect(await queuedJobIds()).toEqual(batch.invocations.map((invocation) => invocation.id))
    })

    it('stops retrying once another batch of the consumer has failed', async () => {
        await insertEventFlow()
        const otherTeam = await createTeamWithPipelines()
        await insertDestination(otherTeam.id)
        const { hogQueue, open: failOtherBatch } = hogQueueFailingOnceOpened()
        const consumer = await startConsumer({ retryBudgetMs: LONG_BUDGET_MS, hogQueue })
        plan = { refuses: () => true, lostCommitReplies: 0 }
        onRefusalAnswered = (refusals) => {
            if (refusals === 2) {
                failOtherBatch()
            }
        }

        const otherBatch = await startBatch(consumer, eventsOfDistinctPeople(1, otherTeam.id))
        const batch = await queueBatch(consumer, eventsOfDistinctPeople(1))

        expect(await otherBatch.failure).toMatchObject({ message: 'destination queue down' })
        expect(batch.failure).toMatchObject({ message: 'destination queue down' })
        expect(enqueuesSeen).toBe(2)
    })

    it('still retries a refused enqueue after the consumer held a batch on a dependency error', async () => {
        await insertEventFlow()
        const consumer = await startConsumer({ retryBudgetMs: LONG_BUDGET_MS })
        jest.spyOn(consumer['hogFlowPipeline'], 'loadHogFlowsForTeams').mockRejectedValueOnce(
            new DependencyUnavailableError('Postgres is down', 'Postgres', new Error('down'))
        )
        const heldBatch = eventsOfDistinctPeople(1).map((event, offset) => createKafkaMessage(event, { offset }))
        await expect(batchHandlerOf(consumer)(heldBatch)).rejects.toThrow('Postgres is down')
        plan = { refuses: (enqueue) => enqueue === 0, lostCommitReplies: 0 }

        const batch = await queueBatch(consumer, eventsOfDistinctPeople(1))

        expect(batch.failure).toBeNull()
        expect(await queuedJobIds()).toEqual(batch.invocations.map((invocation) => invocation.id))
    })

    it.each([
        {
            name: 'one chunk committed and the other was refused past the budget',
            chunkSize: 1,
            refuses: (enqueue: number) => enqueue > 0,
            lostCommitReplies: 0,
            failure: { code: UNDEFINED_TABLE },
            committed: 1,
        },
        {
            name: 'one chunk was refused and its sibling committed but lost its reply',
            chunkSize: 1,
            refuses: (enqueue: number) => enqueue !== 1,
            lostCommitReplies: 1,
            commitWaitsForRefusal: true,
            failure: LOST_REPLY,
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
        async ({ chunkSize, refuses, lostCommitReplies, commitWaitsForRefusal, failure, committed }) => {
            await insertEventFlow(HOG_FLOW_MASK_EXAMPLES.oncePerTimePeriod.trigger_masking)
            const consumer = await startConsumer({ chunkSize, retryBudgetMs: SHORT_BUDGET_MS })
            plan = { refuses, lostCommitReplies }
            const events = eventsOfDistinctPeople(2)
            if (commitWaitsForRefusal) {
                // The lost reply must reach the consumer after the refusal, or the refused chunk is still mid-insert.
                const lock = await admin.connect()
                await lock.query(`BEGIN; LOCK TABLE ${schema}.cyclotron_jobs IN SHARE MODE`)
                onRefusalAnswered = (refusals) => {
                    if (refusals === 1) {
                        void lock.query('COMMIT').finally(() => lock.release())
                    }
                }
            }

            const batch = await queueBatch(consumer, events)
            expect(batch.failure).toMatchObject(failure)
            const queued = await queuedJobIds()
            expect(queued).toHaveLength(committed)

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

    it('releases a refused workflow run before the batch fails for its destination queue', async () => {
        await insertEventFlow(HOG_FLOW_MASK_EXAMPLES.oncePerTimePeriod.trigger_masking)
        await insertDestination(team.id)
        const { hogQueue, open: failDestinationQueue } = hogQueueFailingOnceOpened()
        const consumer = await startConsumer({ retryBudgetMs: LONG_BUDGET_MS, hogQueue })
        plan = { refuses: () => true, lostCommitReplies: 0 }
        const hogflowQueue = consumer['hogflowQueue']
        const enqueue = hogflowQueue.queueInvocations.bind(hogflowQueue)
        jest.spyOn(hogflowQueue, 'queueInvocations').mockImplementation(async (...args) => {
            try {
                return await enqueue(...args)
            } catch (error) {
                // Fails the destination queue once the consumer holds the refusal, while the chunk backs off.
                setImmediate(failDestinationQueue)
                throw error
            }
        })
        // A slow release lets the replay claim first unless the batch waits for the release before it fails.
        const redis = consumer['hogMasker']['redis']
        const usePipeline = redis.usePipeline.bind(redis)
        jest.spyOn(redis, 'usePipeline').mockImplementation(async (options, callback) => {
            if (options.name === 'masker-release') {
                await new Promise((resolve) => setTimeout(resolve, 200))
            }
            return await usePipeline(options, callback)
        })
        const events = eventsOfDistinctPeople(1)

        const batch = await queueBatch(consumer, events)
        expect(batch.failure).toMatchObject({ message: 'destination queue down' })
        plan = { refuses: () => false, lostCommitReplies: 0 }
        await queueBatch(consumer, events)

        expect(await queuedJobIds()).toHaveLength(1)
    })

    it.each([
        {
            name: 'its sibling was refused past the budget',
            events: 2,
            withDestination: false,
            refuses: (enqueue: number) => enqueue > 0,
            failure: { code: UNDEFINED_TABLE },
        },
        {
            name: 'the destination queue failed',
            events: 1,
            withDestination: true,
            refuses: () => false,
            failure: { message: 'destination queue down' },
        },
    ])(
        'fails the batch without waiting for a stalled chunk once $name, and keeps that chunk masked on the replay',
        async ({ events: eventCount, withDestination, refuses, failure }) => {
            await insertEventFlow(HOG_FLOW_MASK_EXAMPLES.oncePerTimePeriod.trigger_masking)
            const { hogQueue, open: failDestinationQueue } = hogQueueFailingOnceOpened()
            if (withDestination) {
                await insertDestination(team.id)
            }
            const consumer = await startConsumer({ chunkSize: 1, retryBudgetMs: SHORT_BUDGET_MS, hogQueue })
            const events = eventsOfDistinctPeople(eventCount)
            plan = {
                refuses: (enqueue) => {
                    // The first insert reaches the edge and then waits on the lock.
                    setImmediate(failDestinationQueue)
                    return refuses(enqueue)
                },
                lostCommitReplies: 0,
            }
            const lock = await admin.connect()
            let batch: Awaited<ReturnType<typeof queueBatch>>
            try {
                await lock.query(`BEGIN; LOCK TABLE ${schema}.cyclotron_jobs IN SHARE MODE`)

                batch = await queueBatch(consumer, events)

                expect(batch.failure).toMatchObject(failure)
            } finally {
                await lock.query('COMMIT')
                lock.release()
            }
            await waitForExpect(async () => expect(await queuedJobIds()).toHaveLength(1))
            const stalledChunk = await queuedJobIds()
            plan = { refuses: () => false, lostCommitReplies: 0 }

            const replay = await queueBatch(consumer, events)

            const workflowRunsOf = (invocations: typeof batch.invocations) =>
                invocations
                    .filter((invocation) => invocation.queue === 'hogflow')
                    .map((invocation) => invocation.state?.event.uuid)
            expect(replay.failure).toBeNull()
            expect(workflowRunsOf(replay.invocations)).toEqual(
                workflowRunsOf(batch.invocations.filter((invocation) => !stalledChunk.includes(invocation.id)))
            )
        }
    )

    it.each([
        {
            name: 'over half of CONSUMER_REBALANCE_TIMEOUT_MS',
            budgetMs: 10_001,
            limit: 'CONSUMER_REBALANCE_TIMEOUT_MS',
        },
        {
            name: 'over half of CONSUMER_BACKGROUND_TASK_TIMEOUT_MS',
            budgetMs: 10_001,
            limit: 'CONSUMER_BACKGROUND_TASK_TIMEOUT_MS',
        },
        {
            name: 'over half of CYCLOTRON_NODE_JANITOR_CLEANUP_GRACE_MS',
            budgetMs: 10_001,
            limit: 'CYCLOTRON_NODE_JANITOR_CLEANUP_GRACE_MS',
        },
        { name: 'too short for a retry', budgetMs: 200, limit: undefined },
        { name: 'below zero', budgetMs: -1, limit: undefined },
    ])('refuses to start with a retry budget $name', ({ budgetMs, limit }) => {
        const limits = {
            CONSUMER_REBALANCE_TIMEOUT_MS: 60_000,
            CONSUMER_BACKGROUND_TASK_TIMEOUT_MS: 60_000,
            CYCLOTRON_NODE_JANITOR_CLEANUP_GRACE_MS: 60_000,
            ...(limit ? { [limit]: 20_000 } : {}),
        }
        expect(
            () =>
                new CdpEventsConsumer(
                    { ...hub, ...limits, CDP_EVENTS_ENQUEUE_RETRY_BUDGET_MS: budgetMs },
                    createCdpConsumerDeps(hub),
                    { hogQueue: createMockJobQueue(), hogflowQueue: createMockJobQueue() }
                )
        ).toThrow(limit ?? 'must be 0 or at least')
    })
})
