import { readFileSync } from 'node:fs'
import path from 'node:path'

import { parseJSON } from '~/common/utils/json-parse'
import { KafkaProducerRegistryComponent } from '~/ingestion/common/outputs/producer-registry'
import {
    getDefaultKafkaDownstreamProducerEnvConfig,
    getDefaultKafkaUpstreamProducerEnvConfig,
} from '~/ingestion/common/outputs/producers'
import { Component, newScope } from '~/ingestion/common/scopes'
import { getDefaultIngestionOutputsConfig } from '~/ingestion/config'
import { createClientWarningsPipeline, createClientWarningsScope } from '~/ingestion/pipelines/clientwarnings'
import { GrpcBatchContext, GrpcIngestContext, GrpcIngestInput } from '~/servers/grpc-stream-ingest-driver'
import { Clickhouse } from '~/tests/helpers/clickhouse'
import { waitForExpect } from '~/tests/helpers/expectations'
import {
    EventBuilder,
    createKafkaMessages,
    createTestWithTeamIngester,
    ensureIngestionE2EInfraReady,
    fetchIngestionWarnings,
} from '~/tests/helpers/ingestion-e2e'
import { ScopedPipelineTestIngester } from '~/tests/helpers/scoped-pipeline-test-ingester'

jest.mock('~/common/utils/logger')

function constComponent<T extends object>(value: T): Component<T> {
    return { start: () => Promise.resolve({ value, stop: () => Promise.resolve() }) }
}

// Envelope pin shared with rust/capture/tests/ingestion_warnings_integration.rs,
// which asserts real capture output against it. Replaying the same artifact here
// tests the consumer against what capture actually produces, instead of a literal
// on this side that can drift from the producer without either test noticing.
const CAPTURE_ENVELOPE_FIXTURE = parseJSON(
    readFileSync(
        path.resolve(__dirname, '../../../../../rust/common/ingestion_warnings/capture_envelope.fixture.json'),
        'utf8'
    )
) as { event: string; properties: Record<string, unknown> }

describe('ClientWarnings consumer E2E', () => {
    const testWithTeamIngester = createTestWithTeamIngester({}, (infra) => {
        const config = { ...infra.config, ...getDefaultIngestionOutputsConfig() }

        // Empty producer env values fall back to the rdkafka defaults (broker
        // `kafka:9092`), which is the same broker the rest of the test suite
        // produces to — so the registry's warnings producer reaches ClickHouse.
        const registryConfig = {
            ...getDefaultKafkaUpstreamProducerEnvConfig(),
            ...getDefaultKafkaDownstreamProducerEnvConfig(),
        }
        const sharedScope = newScope('clientwarnings-e2e-shared', (b) =>
            b
                .add('postgres', constComponent(infra.postgres))
                .add('redisPool', constComponent(infra.redisPool))
                .add('teamManager', constComponent(infra.teamManager))
                .add(
                    'producerRegistry',
                    new KafkaProducerRegistryComponent(infra.config.KAFKA_CLIENT_RACK, registryConfig)
                )
        )

        return new ScopedPipelineTestIngester(
            createClientWarningsScope(config, sharedScope),
            { pipeline: 'clientwarnings', lane: 'unknown' },
            (container) =>
                createClientWarningsPipeline<GrpcIngestInput, GrpcIngestContext, GrpcBatchContext>({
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

    testWithTeamIngester('produces a client_ingestion_warning to ClickHouse', {}, async ({ ingester, team, token }) => {
        const event = new EventBuilder(team)
            .withEvent('$$client_ingestion_warning')
            .withProperties({ $$client_ingestion_warning_message: 'test message' })
            .build()

        const { backgroundTask } = await ingester.handleKafkaBatch(createKafkaMessages([event], token))
        await backgroundTask

        await waitForExpect(async () => {
            const warnings = await fetchIngestionWarnings(clickhouse, team.id)
            expect(warnings.length).toBe(1)
            expect(warnings[0].type).toBe('client_ingestion_warning')
            expect(warnings[0].details.message).toBe('test message')
        }, 30_000)
    })

    testWithTeamIngester(
        'resolves a capture envelope to a structured warning',
        {},
        async ({ ingester, team, token }) => {
            const event = new EventBuilder(team)
                .withEvent(CAPTURE_ENVELOPE_FIXTURE.event)
                .withProperties(CAPTURE_ENVELOPE_FIXTURE.properties)
                .build()

            const { backgroundTask } = await ingester.handleKafkaBatch(createKafkaMessages([event], token))
            await backgroundTask

            await waitForExpect(async () => {
                const warnings = await fetchIngestionWarnings(clickhouse, team.id)
                expect(warnings.length).toBe(1)
                // The structured type survives the trust allowlist rather than
                // being downgraded to `client_ingestion_warning`, and `source`
                // reaches the row so warnings stay attributable to capture.
                expect(warnings[0].type).toBe('missing_event_name')
                expect(warnings[0].source).toBe('capture')
                expect(warnings[0].details).toMatchObject({
                    // v2 materializes its pipeline_step column from this key.
                    pipelineStep: 'capture_validation',
                    count: 2,
                    // Stamped from this side's registry, never from the envelope.
                    category: 'event',
                    severity: 'error',
                })
            }, 30_000)
        }
    )
})
