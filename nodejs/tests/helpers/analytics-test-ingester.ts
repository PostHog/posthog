import { Message } from 'node-rdkafka'

import { GroupRepository } from '~/common/groups/repositories/group-repository.interface'
import { PromiseScheduler } from '~/common/utils/promise-scheduler'
import { SerializedKafkaMessage } from '~/ingestion/api/types'
import {
    AnalyticsIngestionResources,
    StartedAnalyticsIngestion,
    startAnalyticsIngestion,
} from '~/servers/analytics-ingestion'
import { GrpcStreamIngestDriver } from '~/servers/grpc-stream-ingest-driver'
import { IngestionApiServerConfig, resolveIngestionApiServerConfig } from '~/servers/ingestion-api-server'

import { IngesterLike } from './ingestion-e2e'

function serializeKafkaMessage(message: Message): SerializedKafkaMessage {
    const headers: Record<string, string> = {}
    for (const header of message.headers ?? []) {
        for (const [key, value] of Object.entries(header)) {
            headers[key] = value.toString()
        }
    }
    return {
        topic: message.topic,
        partition: message.partition,
        offset: message.offset,
        timestamp: message.timestamp ?? 0,
        key: message.key?.toString() ?? null,
        value: message.value?.toString() ?? null,
        headers,
    }
}

/**
 * The analytics pipeline as the ingestion API server wires it, fed in-process with the batches a consumer would send.
 */
export class AnalyticsTestIngester implements IngesterLike {
    private readonly resources: AnalyticsIngestionResources = {}
    private started?: StartedAnalyticsIngestion
    private driver?: GrpcStreamIngestDriver
    private seq = 0
    private queue: Promise<unknown> = Promise.resolve()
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
        this.driver = new GrpcStreamIngestDriver(this.started.pipeline, this.started.promiseScheduler)
        this.onStarted?.(this)
    }

    /** Resolves when the batch is processed; `backgroundTask` resolves when its side effects are durable. */
    handleKafkaBatch(messages: Message[]): Promise<{ backgroundTask: Promise<void> }> {
        const run = this.queue.then(() => this.processBatch(messages))
        this.queue = run.catch(() => undefined)
        return run
    }

    private async processBatch(messages: Message[]): Promise<{ backgroundTask: Promise<void> }> {
        if (!this.driver) {
            throw new Error('the ingester is not started')
        }
        // The server acks an empty sub-batch without feeding it.
        if (messages.length === 0) {
            return { backgroundTask: Promise.resolve() }
        }
        const seq = this.seq++
        const fed = await this.driver.feed(0, seq, messages.map(serializeKafkaMessage), {
            armedAt: Date.now(),
            softBudgetMs: 0,
        })
        if (!fed.ok) {
            throw new Error(`the pipeline refused the batch (${fed.kind}): ${fed.reason}`)
        }
        const completed = await this.driver.next()
        if (!completed || completed.seq !== seq || completed.unfinished.length > 0) {
            // The caller gets the error below instead of the side effects' outcome, which must not go unhandled.
            completed?.settled.catch(() => undefined)
            throw new Error(
                !completed || completed.seq !== seq
                    ? `expected batch ${seq} to complete, got ${completed?.seq ?? 'nothing'}`
                    : `${completed.unfinished.length} messages of batch ${seq} did not finish`
            )
        }
        return { backgroundTask: completed.settled }
    }

    /** Stops once; a later call answers with the first stop's outcome. */
    stop(): Promise<void> {
        this.stopped ??= this.stopOnce()
        return this.stopped
    }

    private async stopOnce(): Promise<void> {
        await this.queue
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
