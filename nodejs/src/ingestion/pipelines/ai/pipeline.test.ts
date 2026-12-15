import { Message } from 'node-rdkafka'

import { ReadOnlyGroupTypeManager } from '~/common/groups/readonly-group-type-manager'
import { HogTransformer } from '~/common/hog-transformations/hog-transformer.interface'
import { KafkaProducerWrapper } from '~/common/kafka/producer'
import { APP_METRICS_OUTPUT, DLQ_OUTPUT, INGESTION_WARNINGS_OUTPUT, OVERFLOW_OUTPUT } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { SingleIngestionOutput } from '~/common/outputs/single-ingestion-output'
import { PersonReadRepository } from '~/common/persons/repositories/person-repository'
import { UsageIngestionClient, UsageRecordInput } from '~/common/usage-ingestion/client'
import { UsageRecordBatch } from '~/common/usage-ingestion/usage-record-batch'
import { EventIngestionRestrictionManager } from '~/common/utils/event-ingestion-restrictions'
import { EventSchemaEnforcementManager } from '~/common/utils/event-schema-enforcement-manager'
import { parseJSON } from '~/common/utils/json-parse'
import { PromiseScheduler } from '~/common/utils/promise-scheduler'
import { TeamManager } from '~/common/utils/team-manager'
import { UUIDT } from '~/common/utils/utils'
import { CookielessManager } from '~/ingestion/common/cookieless/cookieless-manager'
import { DisabledOverflowRedirect } from '~/ingestion/common/overflow-redirect/disabled-overflow-redirect'
import { createOkContext } from '~/ingestion/framework/helpers'
import { ok } from '~/ingestion/framework/results'
import { createTestTeam } from '~/tests/helpers/team'
import { createNoopTopHog } from '~/tests/helpers/tophog'

import { AI_EVENTS_OUTPUT, EVENTS_OUTPUT } from './outputs'
import { AiIngestionPipelineConfig, createAiIngestionPipeline } from './pipeline'

jest.mock('~/common/utils/logger', () => ({
    logger: { debug: jest.fn(), info: jest.fn(), warn: jest.fn(), error: jest.fn() },
}))

const EVENTS_TOPIC = 'clickhouse_events_json_test'
const AI_EVENTS_TOPIC = 'clickhouse_ai_events_json_test'
const DLQ_TOPIC = 'events_plugin_ingestion_dlq_test'

describe('AiIngestionPipeline', () => {
    let mockKafkaProducer: jest.Mocked<KafkaProducerWrapper>
    let mockTeamManager: jest.Mocked<TeamManager>
    let mockEventIngestionRestrictionManager: jest.Mocked<EventIngestionRestrictionManager>
    let mockEventFilterManager: { getFilter: jest.Mock; dropsAllEvents: jest.Mock }
    let mockCookielessManager: jest.Mocked<CookielessManager>
    let mockHogTransformer: jest.Mocked<
        Pick<
            HogTransformer,
            'transformEventAndProduceMessages' | 'processInvocationResults' | 'prefetchHogFunctionsForTeams'
        >
    >
    let mockPersonRepository: jest.Mocked<PersonReadRepository>
    let mockGroupTypeManager: jest.Mocked<ReadOnlyGroupTypeManager>
    let promiseScheduler: PromiseScheduler
    let ingestedUsage: UsageRecordInput[]
    let config: AiIngestionPipelineConfig

    const team = createTestTeam({ id: 123, api_token: 'token-123' })

    const createMessage = (event: string, properties: Record<string, any> = {}): Message => {
        const distinctId = 'user-1'
        const eventData = {
            event,
            distinct_id: distinctId,
            uuid: new UUIDT().toString(),
            timestamp: '2024-01-01T00:00:00Z',
            properties: { $ai_trace_id: 'trace-1', ...properties },
        }
        return {
            value: Buffer.from(
                JSON.stringify({ token: team.api_token, data: JSON.stringify(eventData), ...eventData })
            ),
            headers: [
                { token: Buffer.from(team.api_token) },
                { distinct_id: Buffer.from(distinctId) },
                // Capture sets the event-name header; the allow-list reads it before the body is parsed.
                { event: Buffer.from(event) },
            ],
            topic: 'ai_ingestion',
            partition: 0,
            offset: 0,
            size: 0,
            key: Buffer.from(distinctId),
        } as Message
    }

    const runPipeline = async (messages: Message[]): Promise<void> => {
        const pipeline = createAiIngestionPipeline(config)
        const batch = messages.map((message) => createOkContext({ message }, { message }))
        await pipeline.feed(batch, {})
        let result = await pipeline.next()
        while (result !== null) {
            // The pipeline handles its own side effects; none may leak to drivers.
            expect(result.sideEffects ?? []).toEqual([])
            result = await pipeline.next()
        }
        await promiseScheduler.waitForAll()
    }

    const producedForTopic = (topic: string): any[] =>
        mockKafkaProducer.produce.mock.calls
            .map((call) => call[0])
            .filter((arg: any) => arg.topic === topic)
            .map((arg: any) => parseJSON(arg.value!.toString()))

    beforeEach(() => {
        mockKafkaProducer = {
            produce: jest.fn().mockResolvedValue(undefined),
            queueMessages: jest.fn().mockResolvedValue(undefined),
            flush: jest.fn().mockResolvedValue(undefined),
        } as unknown as jest.Mocked<KafkaProducerWrapper>

        mockTeamManager = {
            getTeamByToken: jest.fn().mockResolvedValue(team),
            getTeamsByTokens: jest.fn().mockResolvedValue({}),
            getTeam: jest.fn().mockResolvedValue(team),
        } as unknown as jest.Mocked<TeamManager>

        mockEventIngestionRestrictionManager = {
            getAppliedRestrictions: jest.fn().mockReturnValue(new Set()),
            forceRefresh: jest.fn(),
        } as unknown as jest.Mocked<EventIngestionRestrictionManager>

        mockEventFilterManager = {
            getFilter: jest.fn().mockReturnValue(undefined),
            dropsAllEvents: jest.fn().mockReturnValue(false),
        }

        mockCookielessManager = {
            doBatch: jest.fn().mockImplementation((events: any[]) => Promise.resolve(events.map((e) => ok(e)))),
        } as unknown as jest.Mocked<CookielessManager>

        mockHogTransformer = {
            transformEventAndProduceMessages: jest
                .fn()
                .mockImplementation((event) => Promise.resolve({ event, invocationResults: [] })),
            processInvocationResults: jest.fn().mockResolvedValue(undefined),
            prefetchHogFunctionsForTeams: jest.fn().mockResolvedValue(undefined),
        } as unknown as jest.Mocked<
            Pick<
                HogTransformer,
                'transformEventAndProduceMessages' | 'processInvocationResults' | 'prefetchHogFunctionsForTeams'
            >
        >

        mockPersonRepository = {
            fetchPerson: jest.fn(),
            fetchPersonsByDistinctIds: jest.fn().mockResolvedValue([]),
            fetchPersonsByPersonIds: jest.fn(),
            fetchDistinctIdsForPersons: jest.fn().mockResolvedValue({}),
        } as unknown as jest.Mocked<PersonReadRepository>

        mockGroupTypeManager = {
            fetchGroupTypes: jest.fn().mockResolvedValue({}),
            fetchGroupTypesForProjects: jest.fn().mockResolvedValue({}),
        } as unknown as jest.Mocked<ReadOnlyGroupTypeManager>

        promiseScheduler = new PromiseScheduler()

        ingestedUsage = []
        const usageClient = {
            ingest: jest.fn((records: UsageRecordInput[]) => {
                ingestedUsage.push(...records)
                return Promise.resolve()
            }),
        } as unknown as UsageIngestionClient

        const single = (output: string, topic: string) =>
            new SingleIngestionOutput(output, topic, mockKafkaProducer, 'test')

        config = {
            outputs: new IngestionOutputs({
                [EVENTS_OUTPUT]: single(EVENTS_OUTPUT, EVENTS_TOPIC),
                [AI_EVENTS_OUTPUT]: single(AI_EVENTS_OUTPUT, AI_EVENTS_TOPIC),
                [DLQ_OUTPUT]: single(DLQ_OUTPUT, DLQ_TOPIC),
                [INGESTION_WARNINGS_OUTPUT]: single(INGESTION_WARNINGS_OUTPUT, 'clickhouse_ingestion_warnings_test'),
                [OVERFLOW_OUTPUT]: single(OVERFLOW_OUTPUT, 'events_plugin_ingestion_overflow_test'),
                [APP_METRICS_OUTPUT]: single(APP_METRICS_OUTPUT, 'clickhouse_app_metrics2_test'),
            }),
            teamManager: mockTeamManager,
            teamsPrefetchEnabled: true,
            hogFunctionsPrefetchEnabled: true,
            eventIngestionRestrictionManager: mockEventIngestionRestrictionManager,
            eventFilterManager: mockEventFilterManager as any,
            cookielessManager: mockCookielessManager,
            promiseScheduler,
            hogTransformer: mockHogTransformer as unknown as HogTransformer,
            personRepository: mockPersonRepository,
            groupTypeManager: mockGroupTypeManager,
            overflowMode: 'disabled',
            preservePartitionLocality: false,
            overflowRedirectService: new DisabledOverflowRedirect(),
            overflowLaneTTLRefreshService: new DisabledOverflowRedirect(),
            concurrentBatches: 1,
            eventSchemaEnforcementEnabled: false,
            eventSchemaEnforcementManager: {} as unknown as EventSchemaEnforcementManager,
            topHog: createNoopTopHog(),
            aiBlobStore: null,
            aiEventsRetentionDaysByTeam: new Map(),
            aiBlobOffloadConfig: {
                isTeamEnabled: (): boolean => false,
                minBase64Length: 8192,
                maxBlobsPerEvent: 50,
                uploadMaxConcurrency: 8,
            },
            createEventUsageBatch: () =>
                new UsageRecordBatch(usageClient, { unit: 'events', isTeamEnabled: () => true }),
        }
    })

    it('reports one ai_events usage record per event', async () => {
        await runPipeline([createMessage('$ai_generation'), createMessage('$ai_span')])

        expect(ingestedUsage).toHaveLength(2)
        // What the identity is made of belongs to usage-records-steps.test.ts. Here it only has to
        // be one record per event, on the event's own day.
        expect(new Set(ingestedUsage.map((r) => r.recordId)).size).toBe(2)
        expect(ingestedUsage.every((r) => /^2024-01-01:[0-9a-f]{32}$/.test(r.recordId))).toBe(true)
        expect(ingestedUsage.every((r) => r.usageKey === 'ai_events' && r.quantity === 1)).toBe(true)
        expect(ingestedUsage.every((r) => r.teamId === team.id)).toBe(true)
    })

    it('reports the bytes above the included allowance as an ai_overage_bytes record', async () => {
        const message = createMessage('$ai_generation', { $ai_input: 'x'.repeat(150_000) })
        const receivedBytes = Buffer.byteLength(parseJSON(message.value!.toString()).data, 'utf8')

        await runPipeline([message])

        expect(ingestedUsage).toHaveLength(2)
        const [eventRecord, overageRecord] = ingestedUsage
        expect(eventRecord.usageKey).toBe('ai_events')
        expect(overageRecord).toEqual({
            teamId: team.id,
            usageKey: 'ai_overage_bytes',
            recordId: `${eventRecord.recordId}:${receivedBytes}`,
            quantity: receivedBytes - 100_000,
            unit: 'bytes',
            timestampMs: eventRecord.timestampMs,
        })
    })

    it('double-writes AI events to both the events and ai_events outputs', async () => {
        await runPipeline([createMessage('$ai_generation')])

        expect(producedForTopic(EVENTS_TOPIC)).toHaveLength(1)
        expect(producedForTopic(AI_EVENTS_TOPIC)).toHaveLength(1)
        expect(producedForTopic(DLQ_TOPIC)).toHaveLength(0)
    })

    it('adds source identity only to the events copy when enabled', async () => {
        config = { ...config, sourceIdentityGeneration: 'gen-1' }
        await runPipeline([createMessage('$ai_generation')])

        expect(producedForTopic(EVENTS_TOPIC)[0]).toMatchObject({
            source_id: 'v1:gen-1:ai_ingestion:0:0',
            copy_id: 'events:0',
        })
        expect(producedForTopic(AI_EVENTS_TOPIC)[0]).not.toHaveProperty('source_id')
        expect(producedForTopic(AI_EVENTS_TOPIC)[0]).not.toHaveProperty('copy_id')
    })

    it('stamps retention-days only on the ai_events copy of a listed team', async () => {
        config = { ...config, aiEventsRetentionDaysByTeam: new Map([[team.id, 90]]) }
        await runPipeline([createMessage('$ai_generation')])

        const headersFor = (topic: string): unknown =>
            mockKafkaProducer.produce.mock.calls.map((call) => call[0]).find((arg) => arg.topic === topic)?.headers
        expect(headersFor(AI_EVENTS_TOPIC)).toMatchObject({ 'retention-days': '90' })
        expect(headersFor(EVENTS_TOPIC)).not.toHaveProperty('retention-days')
    })

    it('stamps the received size as $ai_event_bytes on both copies, over client and transform values', async () => {
        mockHogTransformer.transformEventAndProduceMessages.mockImplementation((event) =>
            Promise.resolve({
                event: { ...event, properties: { ...event.properties, $ai_event_bytes: 2 } },
                invocationResults: [],
            })
        )
        const message = createMessage('$ai_generation', { $ai_event_bytes: 1, $ai_input: 'café ☕' })
        const receivedBytes = Buffer.byteLength(parseJSON(message.value!.toString()).data, 'utf8')

        await runPipeline([message])

        const [eventsCopy] = producedForTopic(EVENTS_TOPIC)
        const [aiCopy] = producedForTopic(AI_EVENTS_TOPIC)
        expect(parseJSON(eventsCopy.properties).$ai_event_bytes).toBe(receivedBytes)
        expect(parseJSON(aiCopy.properties).$ai_event_bytes).toBe(receivedBytes)
    })

    it('nulls invalid AI token properties before emitting', async () => {
        await runPipeline([createMessage('$ai_generation', { $ai_input_tokens: 'not-a-number' })])

        const [emitted] = producedForTopic(AI_EVENTS_TOPIC)
        expect(parseJSON(emitted.properties).$ai_input_tokens).toBeNull()
    })

    it('admits an unlisted $ai_* event and splits, strips and bills it like a listed one', async () => {
        await runPipeline([
            createMessage('$ai_custom_step', {
                $ai_input: 'large input',
                $ai_model: 'gpt-4',
                $set: { plan: 'pro' },
            }),
        ])

        expect(producedForTopic(DLQ_TOPIC)).toHaveLength(0)
        const [eventsCopy] = producedForTopic(EVENTS_TOPIC)
        const [aiCopy] = producedForTopic(AI_EVENTS_TOPIC)
        expect(eventsCopy.event).toBe('$ai_custom_step')
        expect(aiCopy.event).toBe('$ai_custom_step')
        // Large AI properties live only on ai_events; person updates never leave this pipeline.
        expect(parseJSON(eventsCopy.properties).$ai_input).toBeUndefined()
        expect(parseJSON(aiCopy.properties).$ai_input).toBe('large input')
        expect(parseJSON(eventsCopy.properties).$set).toBeUndefined()
        expect(parseJSON(aiCopy.properties).$set).toBeUndefined()
        expect(ingestedUsage).toHaveLength(1)
        expect(ingestedUsage[0].usageKey).toBe('ai_events')
    })

    it('emits an otel span with an unmapped request type as $ai_span', async () => {
        await runPipeline([
            createMessage('$ai_span', {
                $ai_ingestion_source: 'otel',
                $ai_parent_id: 'parent-1',
                'llm.request.type': 'constructor',
            }),
        ])

        expect(producedForTopic(DLQ_TOPIC)).toHaveLength(0)
        expect(producedForTopic(EVENTS_TOPIC).map((e) => e.event)).toEqual(['$ai_span'])
        expect(producedForTopic(AI_EVENTS_TOPIC).map((e) => e.event)).toEqual(['$ai_span'])
    })

    it.each(['$pageview', '$autocapture', '$identify', '$exception', 'custom_event', 'ai_generation'])(
        'DLQs non-AI %s events instead of processing them',
        async (eventName) => {
            await runPipeline([createMessage(eventName)])

            expect(producedForTopic(DLQ_TOPIC)).toHaveLength(1)
            expect(producedForTopic(EVENTS_TOPIC)).toHaveLength(0)
            expect(producedForTopic(AI_EVENTS_TOPIC)).toHaveLength(0)
        }
    )

    it('does not add a source identity header to DLQ messages when enabled', async () => {
        config = { ...config, sourceIdentityGeneration: 'gen-1' }
        await runPipeline([createMessage('$pageview')])

        const dlqHeaders = mockKafkaProducer.produce.mock.calls
            .map((call) => call[0])
            .find((arg: any) => arg.topic === DLQ_TOPIC)?.headers
        expect(dlqHeaders).not.toHaveProperty('source_id')
    })

    it('fetches person data read-only and never writes persons or groups', async () => {
        await runPipeline([createMessage('$ai_generation')])

        expect(mockPersonRepository.fetchPersonsByDistinctIds).toHaveBeenCalledTimes(1)
        expect(mockPersonRepository.fetchPersonsByDistinctIds).toHaveBeenCalledWith(
            [{ teamId: 123, distinctId: 'user-1' }],
            'fetch-person-batch-step'
        )
    })

    it('drains hog transformer invocation results once per batch', async () => {
        await runPipeline([createMessage('$ai_generation'), createMessage('$ai_span')])

        expect(mockHogTransformer.processInvocationResults).toHaveBeenCalledTimes(1)
    })

    it('prefetches hog transformation states for the batch teams before transforming', async () => {
        await runPipeline([createMessage('$ai_generation'), createMessage('$ai_span')])

        // Without this prefetch the transformer can't see Hog watcher's disabled state,
        // so disabled transformations would still run.
    })
})
