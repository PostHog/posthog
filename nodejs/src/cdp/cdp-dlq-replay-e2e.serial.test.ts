import { createMockJobQueue } from '~/tests/helpers/mocks/job-queue.mock'
import { MockKafkaProducerWrapper } from '~/tests/helpers/mocks/producer.mock'
import { mockFetch } from '~/tests/helpers/mocks/request.mock'

import { randomUUID } from 'crypto'
import { Message } from 'node-rdkafka'
import { register } from 'prom-client'

import { KAFKA_CDP_EVENTS_DLQ, KAFKA_EVENTS_JSON } from '~/common/config/kafka-topics'
import { KafkaConsumer } from '~/common/kafka/consumer/consumer-v1'
import { KafkaProducerWrapper } from '~/common/kafka/producer'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { waitForExpect } from '~/tests/helpers/expectations'
import { TEST_KAFKA_TOPICS, createKafkaTestTopicName, ensureKafkaTopics } from '~/tests/helpers/kafka'
import { getFirstTeam, resetTestDatabase } from '~/tests/helpers/sql'

import { Hub, Team } from '../types'
import { FixtureHogFlowBuilder } from './_tests/builders/hogflow.builder'
import { HOG_EXAMPLES, HOG_FILTERS_EXAMPLES, HOG_INPUTS_EXAMPLES } from './_tests/examples'
import { createIncomingEvent, insertHogFunction } from './_tests/fixtures'
import { insertHogFlow } from './_tests/fixtures-hogflows'
import { CdpCyclotronWorker } from './consumers/cdp-cyclotron-worker.consumer'
import { CdpDlqReplayConsumer } from './consumers/cdp-dlq-replay.consumer'
import { CdpEventsConsumer } from './consumers/cdp-events.consumer'
import { CyclotronJobQueueKafka } from './services/job-queue/job-queue-kafka'
import { CyclotronJobQueuePostgresV2 } from './services/job-queue/job-queue-postgres-v2'
import { JobQueue } from './services/job-queue/job-queue.interface'
import { HogFunctionType } from './types'

const ActualKafkaProducerWrapper = jest.requireActual('~/common/kafka/producer').KafkaProducerWrapper

const BROKEN_INPUTS: HogFunctionType['inputs'] = {
    url: { order: 0, value: 'https://example.com', bytecode: ['_H', 1, 2], bytecode_contract: 'stale' },
}

describe('CDP dead-letter replay', () => {
    jest.setTimeout(60000)

    let hub: Hub
    let team: Team
    let kafkaProducer: KafkaProducerWrapper
    let eventsConsumer: CdpEventsConsumer | undefined
    let replayConsumer: CdpDlqReplayConsumer | undefined
    let cyclotronWorker: CdpCyclotronWorker | undefined
    let dlqTopic: string
    let eventsTopic: string
    let readCount: number

    beforeEach(async () => {
        MockKafkaProducerWrapper.create = jest.fn((...args) => ActualKafkaProducerWrapper.create(...args))

        dlqTopic = createKafkaTestTopicName(KAFKA_CDP_EVENTS_DLQ)
        eventsTopic = createKafkaTestTopicName(KAFKA_EVENTS_JSON)
        readCount = 0
        await ensureKafkaTopics([...TEST_KAFKA_TOPICS, dlqTopic, eventsTopic])
        await resetTestDatabase()

        hub = await createHub()
        hub.CDP_DLQ_ENABLED = true
        hub.CDP_EVENTS_DLQ_TOPIC = dlqTopic
        hub.CDP_DLQ_REPLAY_TOPIC = dlqTopic
        kafkaProducer = await ActualKafkaProducerWrapper.create(hub.KAFKA_CLIENT_RACK)
        team = await getFirstTeam(hub.postgres)
    })

    afterEach(async () => {
        await Promise.all([eventsConsumer?.stop(), replayConsumer?.stop(), cyclotronWorker?.stop()])
        eventsConsumer = undefined
        replayConsumer = undefined
        cyclotronWorker = undefined
        await kafkaProducer.disconnect()
        await closeHub(hub)
    })

    const startEventsConsumer = async (queues: { hogQueue: JobQueue; hogflowQueue: JobQueue }): Promise<void> => {
        eventsConsumer = new CdpEventsConsumer(
            hub,
            createCdpConsumerDeps(hub, kafkaProducer),
            queues,
            eventsTopic,
            `e2e-events-${eventsTopic}`
        )
        await eventsConsumer.start()
    }

    const parkEvent = async (expected = 1, properties?: Record<string, unknown>): Promise<Message[]> => {
        const event = createIncomingEvent(team.id, properties ? { properties: JSON.stringify(properties) } : {})
        await kafkaProducer.produce({
            topic: eventsTopic,
            value: Buffer.from(JSON.stringify(event)),
            key: Buffer.from(event.uuid),
        })
        await kafkaProducer.flush()
        return await readDlqRecords(expected)
    }

    const repairInputs = async (fn: HogFunctionType): Promise<void> => {
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `UPDATE posthog_hogfunction SET inputs = $1 WHERE id = $2`,
            [JSON.stringify(HOG_INPUTS_EXAMPLES.simple_fetch.inputs), fn.id],
            'repair-hog-function-inputs'
        )
    }

    const readDlqRecords = async (expected = 1): Promise<Message[]> => {
        const consumer = new KafkaConsumer(
            {
                topic: dlqTopic,
                groupId: `e2e-read-${dlqTopic}-${++readCount}`,
                autoCommit: false,
                autoOffsetStore: false,
            },
            { 'auto.offset.reset': 'earliest' } as never
        )
        const messages: Message[] = []
        await consumer.connect((batch) => {
            messages.push(...batch)
            return Promise.resolve()
        })
        await waitForExpect(() => expect(messages.length).toBeGreaterThanOrEqual(expected), 30000)
        await consumer.disconnect()
        return messages
    }

    const repairFilters = async (fn: HogFunctionType): Promise<void> => {
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `UPDATE posthog_hogfunction SET filters = $1 WHERE id = $2`,
            [JSON.stringify(HOG_FILTERS_EXAMPLES.no_filters.filters), fn.id],
            'repair-hog-function-filters'
        )
    }

    it('parks an event that cannot build, then rebuilds only that function after the fix', async () => {
        const broken = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
            inputs_schema: [{ key: 'url', type: 'string', label: 'Webhook URL', required: true }],
            inputs: BROKEN_INPUTS,
        })
        const healthy = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })

        await parkEvent()

        expect(sourceQueue.queueInvocations).toHaveBeenCalledWith([expect.objectContaining({ functionId: healthy.id })])

        await repairInputs(broken)

        const replayQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: replayQueue,
            hogflowQueue: replayQueue,
        })
        await replayConsumer.start()

        await waitForExpect(() => {
            expect(replayQueue.queueInvocations).toHaveBeenCalledWith([
                expect.objectContaining({ functionId: broken.id }),
            ])
        }, 30000)

        const replayed = replayQueue.queueInvocations.mock.calls.flatMap(([invocations]: [any[]]) => invocations)
        expect(replayed.map((invocation: any) => invocation.functionId)).toEqual([broken.id])
        expect(replayed[0].queueMetadata).toMatchObject({ replayed_from_dlq: true })
        expect(replayConsumer.counts.replayed).toBe(1)
    })

    it('sends the delivery for real: parked, fixed, replayed, and the destination is called', async () => {
        const broken = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
            inputs_schema: HOG_INPUTS_EXAMPLES.simple_fetch.inputs_schema,
            inputs: { ...HOG_INPUTS_EXAMPLES.simple_fetch.inputs, ...BROKEN_INPUTS },
        })

        const kafkaQueue = new CyclotronJobQueueKafka(hub.KAFKA_CLIENT_RACK, hub, hub.CONSUMER_BATCH_SIZE)
        const postgresQueue = new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)

        await startEventsConsumer({ hogQueue: kafkaQueue, hogflowQueue: postgresQueue })

        await parkEvent()

        expect(mockFetch).not.toHaveBeenCalled()

        await repairInputs(broken)
        cyclotronWorker = new CdpCyclotronWorker(hub, createCdpConsumerDeps(hub, kafkaProducer), kafkaQueue)
        await cyclotronWorker.start()

        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: kafkaQueue,
            hogflowQueue: postgresQueue,
        })
        await replayConsumer.start()

        await waitForExpect(() => {
            expect(mockFetch).toHaveBeenCalledTimes(1)
        }, 30000)

        expect(mockFetch.mock.calls[0][0]).toBe('https://example.com/posthog-webhook')
    }, 60000)

    it('rebuilds one event once when both its records arrive in the same batch', async () => {
        const brokenFilter = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.broken_filters,
            type: 'destination',
        })
        const brokenInputs = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
            inputs_schema: [{ key: 'url', type: 'string', label: 'Webhook URL', required: true }],
            inputs: BROKEN_INPUTS,
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })
        const records = await parkEvent(2)
        expect(records).toHaveLength(2)

        await repairInputs(brokenInputs)
        await repairFilters(brokenFilter)

        const replayQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: replayQueue,
            hogflowQueue: replayQueue,
        })
        await replayConsumer.replayBatch(records)

        const queued = replayQueue.queueInvocations.mock.calls.flatMap(([invocations]: [any[]]) => invocations)
        expect(queued.map((invocation: any) => invocation.functionId).sort()).toEqual(
            [brokenFilter.id, brokenInputs.id].sort()
        )
    })

    it('does not re-send a destination when only the workflow pipeline threw', async () => {
        const healthy = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })

        jest.spyOn(eventsConsumer!['hogFlowExecutor'], 'buildHogFlowInvocations').mockRejectedValue(
            new Error('workflow builder walked off a cliff')
        )

        const records = await parkEvent()
        expect(records).toHaveLength(1)

        expect(sourceQueue.queueInvocations).toHaveBeenCalledWith([expect.objectContaining({ functionId: healthy.id })])

        const replayQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: replayQueue,
            hogflowQueue: replayQueue,
        })
        await replayConsumer.replayBatch(records)

        const queued = replayQueue.queueInvocations.mock.calls.flatMap(([invocations]: [any[]]) => invocations)
        expect(queued.map((invocation: any) => invocation.functionId)).not.toContain(healthy.id)
    })

    it('blocks instead of committing when the destination still fails to build', async () => {
        const broken = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
            inputs_schema: [{ key: 'url', type: 'string', label: 'Webhook URL', required: true }],
            inputs: BROKEN_INPUTS,
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })
        const records = await parkEvent()

        const replayQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: replayQueue,
            hogflowQueue: replayQueue,
        })

        await expect(replayConsumer.replayBatch(records)).rejects.toThrow('still fail to build')
        expect(replayQueue.queueInvocations).not.toHaveBeenCalled()

        await repairInputs(broken)
        await replayConsumer.stop()
        const fixedQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: fixedQueue,
            hogflowQueue: fixedQueue,
        })
        await replayConsumer.replayBatch(records)
        expect(fixedQueue.queueInvocations).toHaveBeenCalledWith([expect.objectContaining({ functionId: broken.id })])
    })

    it('parks a workflow that cannot build, then replays it onto the workflow queue', async () => {
        const flow = await insertHogFlow(
            hub.postgres,
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withSimpleWorkflow({
                    trigger: { type: 'event', filters: HOG_FILTERS_EXAMPLES.broken_filters.filters as any },
                })
                .build()
        )

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })
        const records = await parkEvent()
        expect(records).toHaveLength(1)
        const headers = Object.assign({}, ...(records[0].headers ?? []).map((h: any) => h))
        expect(headers.dlq_hog_flow_ids.toString()).toBe(flow.id)
        expect(headers.dlq_kinds.toString()).toBe('hog_flow')

        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `UPDATE posthog_hogflow SET trigger = $1 WHERE id = $2`,
            [JSON.stringify({ type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters }), flow.id],
            'repair-hog-flow-trigger'
        )

        const hogQueue = createMockJobQueue()
        const hogflowQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue,
            hogflowQueue,
        })
        await replayConsumer.replayBatch(records)

        expect(hogflowQueue.queueInvocations).toHaveBeenCalledWith([expect.objectContaining({ functionId: flow.id })])
        expect(hogQueue.queueInvocations).toHaveBeenCalledWith([])
    })

    it('parks bytes it cannot read, and blocks on them until a version can', async () => {
        await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_INPUTS_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })
        await kafkaProducer.produce({
            topic: eventsTopic,
            value: Buffer.from('not an event at all'),
            key: null,
        })
        await kafkaProducer.flush()

        const records = await readDlqRecords()
        const headers = Object.assign({}, ...(records[0].headers ?? []).map((h: any) => h))
        expect(headers.dlq_step.toString()).toBe('parse')
        expect(headers.dlq_kinds.toString()).toBe('')

        const replayQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: replayQueue,
            hogflowQueue: replayQueue,
        })

        await expect(replayConsumer.replayBatch(records)).rejects.toThrow()
        expect(replayQueue.queueInvocations).not.toHaveBeenCalled()
    })

    it('drains records that were parked long before it ever joined the topic', async () => {
        const fn = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
            inputs_schema: [{ key: 'url', type: 'string', label: 'Webhook URL', required: true }],
            inputs: BROKEN_INPUTS,
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })
        await parkEvent()
        await repairInputs(fn)

        const drainQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: drainQueue,
            hogflowQueue: drainQueue,
        })
        await replayConsumer.start()

        await waitForExpect(() => {
            expect(drainQueue.queueInvocations).toHaveBeenCalledWith([expect.objectContaining({ functionId: fn.id })])
        }, 30000)
    })

    it('crashes on a record that still fails, commits nothing, and replays it once the fix is out', async () => {
        const broken = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
            inputs_schema: [{ key: 'url', type: 'string', label: 'Webhook URL', required: true }],
            inputs: BROKEN_INPUTS,
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })
        await parkEvent()

        const blockedQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: blockedQueue,
            hogflowQueue: blockedQueue,
        })
        await replayConsumer.start()
        await expect((replayConsumer['kafkaConsumer'] as any).consumerLoop).rejects.toThrow('still fail to build')
        expect(blockedQueue.queueInvocations).not.toHaveBeenCalled()

        await repairInputs(broken)
        await replayConsumer.stop()
        const fixedQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: fixedQueue,
            hogflowQueue: fixedQueue,
        })
        await replayConsumer.start()

        await waitForExpect(() => {
            expect(fixedQueue.queueInvocations).toHaveBeenCalledWith([
                expect.objectContaining({ functionId: broken.id }),
            ])
        }, 30000)
    })

    it('sends nothing again after a restart, only what was parked since', async () => {
        const broken = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
            inputs_schema: [{ key: 'url', type: 'string', label: 'Webhook URL', required: true }],
            inputs: BROKEN_INPUTS,
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })
        const [first] = await parkEvent()
        await repairInputs(broken)

        const firstQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: firstQueue,
            hogflowQueue: firstQueue,
        })
        await replayConsumer.start()
        await waitForExpect(() => expect(firstQueue.queueInvocations).toHaveBeenCalled(), 30000)
        await replayConsumer.stop()

        const later = { ...parseJSON(first.value!.toString()), uuid: randomUUID() }
        await kafkaProducer.produce({
            topic: dlqTopic,
            value: Buffer.from(JSON.stringify(later)),
            key: Buffer.from(later.uuid),
            headers: Object.fromEntries(
                (first.headers ?? []).flatMap((header) =>
                    Object.entries(header).map(([key, value]) => [key, value.toString()])
                )
            ),
        })
        await kafkaProducer.flush()

        const secondQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: secondQueue,
            hogflowQueue: secondQueue,
        })
        await replayConsumer.start()
        await waitForExpect(() => expect(secondQueue.queueInvocations).toHaveBeenCalled(), 30000)

        const replayed = secondQueue.queueInvocations.mock.calls.flatMap(([invocations]: [any[]]) => invocations)
        expect(replayed.map((invocation: any) => invocation.state.globals.event.uuid)).toEqual([later.uuid])
    })

    it("passes over a record whose source now fails for the owner's reasons", async () => {
        const fn = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
            inputs_schema: [{ key: 'url', type: 'string', label: 'Webhook URL', required: true }],
            inputs: BROKEN_INPUTS,
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })
        const records = await parkEvent(1, { payload: '{' })

        await repairInputs(fn)
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `UPDATE posthog_hogfunction SET filters = $1 WHERE id = $2`,
            [JSON.stringify(HOG_FILTERS_EXAMPLES.filters_bad_event_json.filters), fn.id],
            'owner-breaks-the-filter'
        )

        const replayQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: replayQueue,
            hogflowQueue: replayQueue,
        })

        await expect(replayConsumer.replayBatch(records)).resolves.toBeUndefined()
        const queued = replayQueue.queueInvocations.mock.calls.flatMap(([invocations]: [any[]]) => invocations)
        expect(queued).toEqual([])
    })

    const replayedRecords = async (outcome: string): Promise<number> => {
        const metric = await register.getSingleMetric('cdp_dlq_replay_records_total')!.get()
        return metric.values.find((value) => value.labels.outcome === outcome)?.value ?? 0
    }

    it('skips a record whose team no longer exists instead of blocking on it', async () => {
        const fn = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
            inputs_schema: [{ key: 'url', type: 'string', label: 'Webhook URL', required: true }],
            inputs: BROKEN_INPUTS,
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })
        const [parked] = await parkEvent()
        await repairInputs(fn)
        const orphaned = {
            ...parked,
            value: Buffer.from(JSON.stringify({ ...parseJSON(parked.value!.toString()), team_id: 999_999 })),
        }

        const replayQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: replayQueue,
            hogflowQueue: replayQueue,
        })
        const before = await replayedRecords('unreplayable')

        await expect(replayConsumer.replayBatch([orphaned])).resolves.toBeUndefined()

        const queued = replayQueue.queueInvocations.mock.calls.flatMap(([invocations]: [any[]]) => invocations)
        expect(queued).toEqual([])
        expect((await replayedRecords('unreplayable')) - before).toBe(1)
    })

    it('counts an event whose named destination was turned off before the replay', async () => {
        const fn = await insertHogFunction(hub.postgres, team.id, {
            ...HOG_EXAMPLES.simple_fetch,
            ...HOG_FILTERS_EXAMPLES.no_filters,
            type: 'destination',
            inputs_schema: [{ key: 'url', type: 'string', label: 'Webhook URL', required: true }],
            inputs: BROKEN_INPUTS,
        })

        const sourceQueue = createMockJobQueue()
        await startEventsConsumer({ hogQueue: sourceQueue, hogflowQueue: sourceQueue })
        const records = await parkEvent()
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `UPDATE posthog_hogfunction SET enabled = false WHERE id = $1`,
            [fn.id],
            'disable-hog-function'
        )

        const replayQueue = createMockJobQueue()
        replayConsumer = new CdpDlqReplayConsumer(hub, createCdpConsumerDeps(hub, kafkaProducer), {
            hogQueue: replayQueue,
            hogflowQueue: replayQueue,
        })
        const before = await replayedRecords('filtered_out')

        await replayConsumer.replayBatch(records)

        const queued = replayQueue.queueInvocations.mock.calls.flatMap(([invocations]: [any[]]) => invocations)
        expect(queued).toEqual([])
        expect((await replayedRecords('filtered_out')) - before).toBe(1)
    })
})
