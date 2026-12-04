import { Message } from 'node-rdkafka'

import { TophogOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { SerializedKafkaMessage } from '~/ingestion/api/types'
import { ContainerWithPromiseScheduler } from '~/ingestion/common/ingestion-consumer'
import { Scope, extend } from '~/ingestion/common/scopes'
import { TopHog, TopHogComponent } from '~/ingestion/framework/tophog'
import { GrpcIngestPipeline, GrpcStreamIngestDriver } from '~/servers/grpc-stream-ingest-driver'

import { IngesterLike } from './ingestion-e2e'

export function serializeKafkaMessage(message: Message): SerializedKafkaMessage {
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

/** Feeds batches to a pipeline's stream driver one at a time, as one consumer stream does. */
export class StreamDriverFeeder {
    private seq = 0
    private queue: Promise<unknown> = Promise.resolve()

    constructor(private readonly driver: GrpcStreamIngestDriver) {}

    /** Resolves when the batch is processed; `backgroundTask` resolves when its side effects are durable. */
    feed(messages: Message[]): Promise<{ backgroundTask: Promise<void> }> {
        const run = this.queue.then(() => this.processBatch(messages))
        this.queue = run.catch(() => undefined)
        return run
    }

    /** Resolves when every batch fed so far has been processed. */
    async idle(): Promise<void> {
        await this.queue
    }

    private async processBatch(messages: Message[]): Promise<{ backgroundTask: Promise<void> }> {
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
}

/**
 * A scoped pipeline as the ingestion API server wires it, fed in-process with the batches a consumer would send.
 */
export class ScopedPipelineTestIngester<
    S extends ContainerWithPromiseScheduler & { outputs: IngestionOutputs<TophogOutput> },
> implements IngesterLike
{
    private feeder?: StreamDriverFeeder
    private stopScope?: () => Promise<void>

    constructor(
        private readonly scope: Scope<S>,
        private readonly labels: { pipeline: string; lane: string },
        private readonly createPipeline: (container: S & { topHog: TopHog }) => GrpcIngestPipeline
    ) {}

    async start(): Promise<void> {
        const scopeWithTopHog = extend(this.scope, 'tophog', (container, builder) =>
            builder.add('topHog', new TopHogComponent({ outputs: container.outputs, ...this.labels }))
        )
        const { container, stop } = await scopeWithTopHog.start()
        this.stopScope = stop
        this.feeder = new StreamDriverFeeder(
            new GrpcStreamIngestDriver(this.createPipeline(container), container.promiseScheduler)
        )
    }

    handleKafkaBatch(messages: Message[]): Promise<{ backgroundTask: Promise<void> }> {
        if (!this.feeder) {
            return Promise.reject(new Error('the ingester is not started'))
        }
        return this.feeder.feed(messages)
    }

    async stop(): Promise<void> {
        await this.feeder?.idle()
        await this.stopScope?.()
    }
}
