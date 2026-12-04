import { Message } from 'node-rdkafka'

import { GroupRepository } from '~/common/groups/repositories/group-repository.interface'
import { PromiseScheduler } from '~/common/utils/promise-scheduler'
import {
    AnalyticsIngestionResources,
    StartedAnalyticsIngestion,
    startAnalyticsIngestion,
} from '~/servers/analytics-ingestion'
import { GrpcStreamIngestDriver } from '~/servers/grpc-stream-ingest-driver'
import { IngestionApiServerConfig, resolveIngestionApiServerConfig } from '~/servers/ingestion-api-server'

import { IngesterLike } from './ingestion-e2e'
import { StreamDriverFeeder } from './scoped-pipeline-test-ingester'

/**
 * The analytics pipeline as the ingestion API server wires it, fed in-process with the batches a consumer would send.
 */
export class AnalyticsTestIngester implements IngesterLike {
    private readonly resources: AnalyticsIngestionResources = {}
    private started?: StartedAnalyticsIngestion
    private feeder?: StreamDriverFeeder
    private stopped?: Promise<void>

    private readonly config: IngestionApiServerConfig

    constructor(
        overrides: Partial<IngestionApiServerConfig>,
        /** Runs once the pipeline is built, for a test that observes what the pipeline holds. */
        private readonly onStarted?: (ingester: AnalyticsTestIngester) => void
    ) {
        this.config = resolveIngestionApiServerConfig(overrides)
    }

    get groupRepository(): GroupRepository {
        if (!this.started) {
            throw new Error('the ingester is not started')
        }
        return this.started.groupRepository
    }

    async start(): Promise<void> {
        this.started = await startAnalyticsIngestion(this.config, new PromiseScheduler(), this.resources)
        this.feeder = new StreamDriverFeeder(
            new GrpcStreamIngestDriver(this.started.pipeline, this.started.promiseScheduler)
        )
        this.onStarted?.(this)
    }

    handleKafkaBatch(messages: Message[]): Promise<{ backgroundTask: Promise<void> }> {
        if (!this.feeder) {
            return Promise.reject(new Error('the ingester is not started'))
        }
        return this.feeder.feed(messages)
    }

    /** Stops once; a later call answers with the first stop's outcome. */
    stop(): Promise<void> {
        this.stopped ??= this.stopOnce()
        return this.stopped
    }

    private async stopOnce(): Promise<void> {
        await this.feeder?.idle()
        try {
            await this.started?.stop()
        } finally {
            const { redisPool, cookielessRedisPool, featureFlagCalledDedupRedisPool } = this.resources
            const redisPools = [redisPool, cookielessRedisPool, featureFlagCalledDedupRedisPool].filter(
                (pool) => pool !== undefined
            )
            await this.resources.pubsub?.stop()
            await Promise.allSettled([...redisPools.map((pool) => pool.drain()), this.resources.postgres?.end()])
            await Promise.all(redisPools.map((pool) => pool.clear()))
            this.resources.cookielessManager?.shutdown()
            await this.resources.ingestionProducerRegistry?.disconnectAll()
        }
    }
}
