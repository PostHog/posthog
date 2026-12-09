import { Message } from 'node-rdkafka'

import { KafkaProducerWrapper } from '~/common/kafka/producer'
import { APP_METRICS_OUTPUT, DLQ_OUTPUT, INGESTION_WARNINGS_OUTPUT, TOPHOG_OUTPUT } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { SingleIngestionOutput } from '~/common/outputs/single-ingestion-output'
import { EventIngestionRestrictionManager } from '~/common/utils/event-ingestion-restrictions'
import { parseJSON } from '~/common/utils/json-parse'
import { PromiseScheduler } from '~/common/utils/promise-scheduler'
import { TeamManager } from '~/common/utils/team-manager'
import { UUIDT } from '~/common/utils/utils'
import { CookielessManager } from '~/ingestion/common/cookieless/cookieless-manager'
import { EventFilterManager } from '~/ingestion/common/event-filters'
import { BatchBudget } from '~/ingestion/framework/batch-budget'
import { createOkContext } from '~/ingestion/framework/helpers'
import { PipelineResult, drop, isTimeoutResult, ok } from '~/ingestion/framework/results'
import { buildHeatmapRedirect } from '~/ingestion/pipelines/analytics/steps/redirect-heatmap-data-step'
import { createTestEventHeaders } from '~/tests/helpers/event-headers'
import { createTestPipelineEvent } from '~/tests/helpers/pipeline-event'
import { createTestTeam } from '~/tests/helpers/team'
import { createNoopTopHog } from '~/tests/helpers/tophog'

import { HEATMAPS_OUTPUT } from './outputs'
import { HeatmapsPipelineConfig, createHeatmapsPipeline } from './pipeline'

jest.mock('~/common/utils/logger', () => ({
    logger: { debug: jest.fn(), info: jest.fn(), warn: jest.fn(), error: jest.fn() },
}))

const HEATMAPS_TOPIC = 'clickhouse_heatmap_events_test'
const DLQ_TOPIC = 'events_plugin_ingestion_dlq_test'

describe('HeatmapsPipeline', () => {
    let mockKafkaProducer: jest.Mocked<KafkaProducerWrapper>
    let mockTeamManager: jest.Mocked<TeamManager>
    let mockEventIngestionRestrictionManager: jest.Mocked<EventIngestionRestrictionManager>
    let mockEventFilterManager: jest.Mocked<EventFilterManager>
    let mockCookielessManager: jest.Mocked<CookielessManager>
    let promiseScheduler: PromiseScheduler
    let config: HeatmapsPipelineConfig

    const team = createTestTeam({ id: 123, api_token: 'token-123', heatmaps_opt_in: true })

    const heatmapProperties = {
        $session_id: 'session-1',
        $viewport_width: 1024,
        $viewport_height: 768,
        $current_url: 'http://localhost:3000/',
        $heatmap_data: {
            'http://localhost:3000/': [{ x: 100, y: 200, target_fixed: false, type: 'click' }],
        },
    }

    const createMessage = (event: string, properties: Record<string, any> = heatmapProperties): Message => {
        const distinctId = 'user-1'
        const eventData = {
            event,
            distinct_id: distinctId,
            uuid: new UUIDT().toString(),
            timestamp: '2024-01-01T00:00:00Z',
            properties,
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
            topic: 'heatmaps_ingestion',
            partition: 0,
            offset: 0,
            size: 0,
            key: Buffer.from(distinctId),
        } as Message
    }

    const runPipeline = async (messages: Message[], budget?: BatchBudget): Promise<PipelineResult<unknown>[]> => {
        const pipeline = createHeatmapsPipeline(config)
        const batch = messages.map((message) => createOkContext({ message }, { message }))
        await pipeline.feed(batch, {}, budget)
        const results: PipelineResult<unknown>[] = []
        let result = await pipeline.next()
        while (result !== null) {
            // The pipeline handles its own side effects; none may leak to drivers.
            expect(result.sideEffects ?? []).toEqual([])
            results.push(...result.elements.map((element) => element.result))
            result = await pipeline.next()
        }
        await promiseScheduler.waitForAll()
        return results
    }

    const heatmapsProducedFor = (): any[] =>
        mockKafkaProducer.queueMessages.mock.calls
            .map((call) => call[0])
            .filter((arg: any) => arg.topic === HEATMAPS_TOPIC)
            .flatMap((arg: any) => arg.messages.map((m: { value: Buffer }) => parseJSON(m.value.toString())))

    const dlqProducedFor = (): any[] =>
        mockKafkaProducer.produce.mock.calls.map((call) => call[0]).filter((arg: any) => arg.topic === DLQ_TOPIC)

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
        } as unknown as jest.Mocked<EventFilterManager>

        // Passthrough by default: events round-trip unchanged. The apply step reads `.value.event`
        // from each result, so returning `ok(e)` leaves the distinct id untouched.
        mockCookielessManager = {
            doBatch: jest.fn().mockImplementation((events: any[]) => Promise.resolve(events.map((e) => ok(e)))),
        } as unknown as jest.Mocked<CookielessManager>

        promiseScheduler = new PromiseScheduler()

        config = {
            outputs: new IngestionOutputs({
                [HEATMAPS_OUTPUT]: new SingleIngestionOutput(
                    HEATMAPS_OUTPUT,
                    HEATMAPS_TOPIC,
                    mockKafkaProducer,
                    'test'
                ),
                [DLQ_OUTPUT]: new SingleIngestionOutput(DLQ_OUTPUT, DLQ_TOPIC, mockKafkaProducer, 'test'),
                [INGESTION_WARNINGS_OUTPUT]: new SingleIngestionOutput(
                    INGESTION_WARNINGS_OUTPUT,
                    'clickhouse_ingestion_warnings_test',
                    mockKafkaProducer,
                    'test'
                ),
                [APP_METRICS_OUTPUT]: new SingleIngestionOutput(
                    APP_METRICS_OUTPUT,
                    'clickhouse_app_metrics2_test',
                    mockKafkaProducer,
                    'test'
                ),
                [TOPHOG_OUTPUT]: new SingleIngestionOutput(TOPHOG_OUTPUT, 'tophog_test', mockKafkaProducer, 'test'),
            }),
            topHog: createNoopTopHog(),
            teamManager: mockTeamManager,
            teamsPrefetchEnabled: true,
            concurrentBatches: 1,
            eventIngestionRestrictionManager: mockEventIngestionRestrictionManager,
            eventFilterManager: mockEventFilterManager,
            cookielessManager: mockCookielessManager,
            promiseScheduler,
        }
    })

    it('extracts heatmap data from $$heatmap events', async () => {
        await runPipeline([createMessage('$$heatmap')])

        const heatmaps = heatmapsProducedFor()
        expect(heatmaps).toHaveLength(1)
        expect(heatmaps[0].type).toBe('click')
        expect(heatmaps[0].session_id).toBe('session-1')
        expect(dlqProducedFor()).toHaveLength(0)
    })

    it('extracts the same rows from the analytics lane’s redirect of a capture v1 event as from capture’s', async () => {
        const scrollDepth = { $prev_pageview_pathname: '/previous', $prev_pageview_max_scroll: 900 }
        await runPipeline([createMessage('$$heatmap', { ...heatmapProperties, ...scrollDepth })])
        const fromCapture = heatmapsProducedFor()
        mockKafkaProducer.queueMessages.mockClear()

        const redirect = buildHeatmapRedirect(
            createTestPipelineEvent({
                distinct_id: 'user-1',
                timestamp: '2024-01-01T00:00:00Z',
                properties: { ...heatmapProperties, ...scrollDepth, $browser: 'Chrome' },
            }),
            createTestEventHeaders({ token: team.api_token })
        )!
        await runPipeline([
            {
                value: redirect.value,
                headers: Object.entries(redirect.headers!).map(([key, value]) => ({ [key]: Buffer.from(value) })),
                topic: 'heatmaps_ingestion',
                partition: 0,
                offset: 0,
                size: 0,
                key: Buffer.from(redirect.key),
            } as Message,
        ])

        // A click and the previous page's scroll depth.
        expect(fromCapture).toHaveLength(2)
        expect(heatmapsProducedFor()).toEqual(fromCapture)
        expect(dlqProducedFor()).toHaveLength(0)
    })

    it('extracts heatmaps using the cookieless-rewritten distinct id', async () => {
        // Cookieless events arrive with a sentinel distinct id; the cookieless step rewrites it to a
        // deterministic hash, which extraction must use.
        mockCookielessManager.doBatch.mockImplementation((events: any[]) =>
            Promise.resolve(events.map((e) => ok({ ...e, event: { ...e.event, distinct_id: 'hashed-cookieless-id' } })))
        )

        await runPipeline([createMessage('$$heatmap')])

        const heatmaps = heatmapsProducedFor()
        expect(heatmaps).toHaveLength(1)
        expect(heatmaps[0].distinct_id).toBe('hashed-cookieless-id')
        expect(mockCookielessManager.doBatch).toHaveBeenCalledTimes(1)
    })

    it('drops $$heatmap events that cookieless processing rejects', async () => {
        mockCookielessManager.doBatch.mockImplementation((events: any[]) =>
            Promise.resolve(events.map(() => drop('cookieless_team_disabled')))
        )

        await runPipeline([createMessage('$$heatmap')])

        expect(heatmapsProducedFor()).toHaveLength(0)
        expect(dlqProducedFor()).toHaveLength(0)
    })

    it.each(['$pageview', '$autocapture', '$identify', '$exception', '$$client_ingestion_warning', 'custom_event'])(
        'DLQs %s events instead of processing them as heatmaps',
        async (eventName) => {
            await runPipeline([createMessage(eventName)])

            expect(dlqProducedFor()).toHaveLength(1)
            expect(heatmapsProducedFor()).toHaveLength(0)
        }
    )

    it('drops $$heatmap events when the team has opted out', async () => {
        const optedOutTeam = createTestTeam({ id: 456, api_token: 'token-456', heatmaps_opt_in: false })
        mockTeamManager.getTeamByToken.mockResolvedValue(optedOutTeam)

        await runPipeline([createMessage('$$heatmap')])

        // Opt-out is a drop, not a DLQ — nothing is produced anywhere.
        expect(heatmapsProducedFor()).toHaveLength(0)
        expect(dlqProducedFor()).toHaveLength(0)
    })

    it('finishes an event whose time budget runs out during cookieless processing', async () => {
        jest.useFakeTimers()
        try {
            const softAt = Date.now() + 1000
            mockCookielessManager.doBatch.mockImplementation((events: any[]) => {
                jest.setSystemTime(softAt)
                return Promise.resolve(events.map((e) => ok(e)))
            })

            const results = await runPipeline([createMessage('$$heatmap')], BatchBudget.softDeadline(softAt))

            expect(results.map((result) => isTimeoutResult(result))).toEqual([false])
            expect(heatmapsProducedFor()).toHaveLength(1)
        } finally {
            jest.useRealTimers()
        }
    })
})
