import { CookielessManagerComponent } from '~/ingestion/common/cookieless/cookieless-manager'
import { KafkaProducerRegistryComponent } from '~/ingestion/common/outputs/producer-registry'
import {
    getDefaultKafkaDownstreamProducerEnvConfig,
    getDefaultKafkaUpstreamProducerEnvConfig,
} from '~/ingestion/common/outputs/producers'
import { Component, newScope } from '~/ingestion/common/scopes'
import { getDefaultIngestionOutputsConfig } from '~/ingestion/config'
import { createHeatmapsPipeline, createHeatmapsScope } from '~/ingestion/pipelines/heatmaps'
import { GrpcBatchContext, GrpcIngestContext, GrpcIngestInput } from '~/servers/grpc-stream-ingest-driver'
import { Clickhouse } from '~/tests/helpers/clickhouse'
import { waitForExpect } from '~/tests/helpers/expectations'
import {
    EventBuilder,
    createKafkaMessages,
    createTestWithTeamIngester,
    ensureIngestionE2EInfraReady,
} from '~/tests/helpers/ingestion-e2e'
import { ScopedPipelineTestIngester } from '~/tests/helpers/scoped-pipeline-test-ingester'

jest.mock('~/common/utils/logger')

function constComponent<T extends object>(value: T): Component<T> {
    return { start: () => Promise.resolve({ value, stop: () => Promise.resolve() }) }
}

async function fetchHeatmaps(clickhouse: Clickhouse, teamId: number): Promise<any[]> {
    return (await clickhouse.query(`SELECT * FROM heatmaps WHERE team_id = ${teamId}`)) as unknown as any[]
}

describe('Heatmaps consumer E2E', () => {
    const testWithTeamIngester = createTestWithTeamIngester({}, (infra) => {
        const config = { ...infra.config, ...getDefaultIngestionOutputsConfig() }

        // Empty producer env values fall back to the rdkafka defaults (broker
        // `kafka:9092`), which is the same broker the rest of the test suite
        // produces to — so the registry's heatmaps producer reaches ClickHouse.
        const registryConfig = {
            ...getDefaultKafkaUpstreamProducerEnvConfig(),
            ...getDefaultKafkaDownstreamProducerEnvConfig(),
        }
        const sharedScope = newScope('heatmaps-e2e-shared', (b) =>
            b
                .add('postgres', constComponent(infra.postgres))
                .add('redisPool', constComponent(infra.redisPool))
                .add('teamManager', constComponent(infra.teamManager))
                .add('cookielessManager', new CookielessManagerComponent(infra.config, infra.redisPool))
                .add(
                    'producerRegistry',
                    new KafkaProducerRegistryComponent(infra.config.KAFKA_CLIENT_RACK, registryConfig)
                )
        )

        return new ScopedPipelineTestIngester(
            createHeatmapsScope(config, sharedScope),
            { pipeline: 'heatmaps', lane: 'unknown' },
            (container) =>
                createHeatmapsPipeline<GrpcIngestInput, GrpcIngestContext, GrpcBatchContext>({
                    ...container,
                    teamsPrefetchEnabled: config.TEAMS_PREFETCH_ENABLED,
                    concurrentBatches: config.INGESTION_WORKER_CONCURRENT_BATCHES,
                })
        )
    })

    let clickhouse: Clickhouse

    beforeAll(async () => {
        clickhouse = Clickhouse.create()
        await ensureIngestionE2EInfraReady()
    })

    afterAll(() => {
        clickhouse.close()
    })

    testWithTeamIngester('extracts heatmap data to ClickHouse', {}, async ({ ingester, team, token }) => {
        const event = new EventBuilder(team)
            .withEvent('$$heatmap')
            .withProperties({
                $session_id: 'session-1',
                $viewport_width: 1024,
                $viewport_height: 768,
                $current_url: 'http://localhost:3000/',
                $heatmap_data: {
                    'http://localhost:3000/': [{ x: 100, y: 200, target_fixed: false, type: 'click' }],
                },
            })
            .build()

        const { backgroundTask } = await ingester.handleKafkaBatch(createKafkaMessages([event], token))
        await backgroundTask

        await waitForExpect(async () => {
            const heatmaps = await fetchHeatmaps(clickhouse, team.id)
            expect(heatmaps.length).toBe(1)
            expect(heatmaps[0].type).toBe('click')
            expect(heatmaps[0].session_id).toBe('session-1')
        }, 30_000)
    })
})
