import { DateTime } from 'luxon'
import { Message } from 'node-rdkafka'
import { compress, uncompress } from 'snappy'

import type { CommonConfig } from '~/common/config'
import { KafkaConsumerInterface, createKafkaConsumer } from '~/common/kafka/consumer'
import { KafkaProducerWrapper } from '~/common/kafka/producer'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'

import { HealthCheckResult, HealthCheckResultError } from '../../../types'
import { CdpConfig } from '../../config'
import { CyclotronJobInvocation, CyclotronJobInvocationResult, CyclotronJobQueueKind } from '../../types'
import { EncryptedFields } from '../../utils/encryption-utils'
import { StateOpener, openSealedState } from '../cyclotron-v2/job-codec'
import { ConsumerOptions, JobQueue } from './job-queue.interface'
import { cdpJobSizeCompressedKb, cdpJobSizeKb, createInvocationSanitizer, observeConsumedBatch } from './shared'

export const cyclotronTopic = (queue: CyclotronJobQueueKind): string => `cdp_cyclotron_${queue}`

export class CyclotronJobQueueKafka implements JobQueue {
    private kafkaConsumer?: KafkaConsumerInterface
    private kafkaProducer?: KafkaProducerWrapper
    private queue?: CyclotronJobQueueKind
    private consumeBatch?: (invocations: CyclotronJobInvocation[]) => Promise<{ backgroundTask: Promise<any> }>
    private sanitizer: ReturnType<typeof createInvocationSanitizer>
    private stateOpener: StateOpener

    constructor(
        private kafkaClientRack: string | undefined,
        private config: Pick<
            CdpConfig,
            | 'CDP_CYCLOTRON_COMPRESS_KAFKA_DATA'
            | 'CDP_CYCLOTRON_STRIP_PERSON_FROM_STATE_TEAMS'
            | 'CDP_SEALED_STATE_KEYS'
        > &
            Pick<CommonConfig, 'ENCRYPTION_SALT_KEYS'>,
        private consumerBatchSize: number
    ) {
        this.sanitizer = createInvocationSanitizer(config)
        this.stateOpener = new EncryptedFields(config.CDP_SEALED_STATE_KEYS)
    }

    public async startAsProducer() {
        if (this.kafkaProducer) {
            return
        }
        this.kafkaProducer = await KafkaProducerWrapper.create(this.kafkaClientRack, 'CDP_PRODUCER')
    }

    public async startAsConsumer(
        queue: CyclotronJobQueueKind,
        consumeBatch: (invocations: CyclotronJobInvocation[]) => Promise<{ backgroundTask: Promise<any> }>,
        { crashGuard: buildCrashGuard, ...consumerOverrides }: ConsumerOptions = {}
    ) {
        this.queue = queue
        this.consumeBatch = consumeBatch

        const groupId = `cdp-cyclotron-${this.queue}-consumer`
        const topic = cyclotronTopic(this.queue)

        this.kafkaConsumer = createKafkaConsumer({ groupId, topic, callEachBatchWhenEmpty: true, ...consumerOverrides })

        const crashGuard = buildCrashGuard?.({
            groupId,
            produce: (message) => this.getKafkaProducer().produce(message),
        })

        logger.info('🔄', 'Connecting kafka consumer', { groupId, topic, quarantineMode: crashGuard?.mode ?? 'off' })
        await this.kafkaConsumer.connect(async (messages) => {
            const { backgroundTask } = crashGuard
                ? await crashGuard.run(messages, (kept) => this.consumeKafkaBatch(kept))
                : await this.consumeKafkaBatch(messages)
            return { backgroundTask }
        })
    }

    public async stopConsumer() {
        await this.kafkaConsumer?.disconnect()
        this.kafkaConsumer = undefined
    }

    public async stopProducer() {
        const producer = this.kafkaProducer
        this.kafkaProducer = undefined
        await producer?.disconnect()
    }

    public isHealthy(): HealthCheckResult {
        if (!this.kafkaConsumer) {
            return new HealthCheckResultError('Kafka consumer not initialized', {})
        }
        return this.kafkaConsumer.isHealthy()
    }

    public async queueInvocations(invocations: CyclotronJobInvocation[]) {
        if (invocations.length === 0) {
            return
        }

        const producer = this.getKafkaProducer()

        const messages = this.sanitizer.sanitizeInvocations(invocations).map((x) => {
            const jsonString = JSON.stringify(serializeInvocation(x))
            cdpJobSizeKb.labels('kafka').observe(jsonString.length / 1024)

            return {
                jsonString,
                queue: x.queue,
                id: x.id,
                functionId: x.functionId,
                teamId: x.teamId,
            }
        })

        await Promise.all(
            messages.map(async (msg) => {
                const value = this.config.CDP_CYCLOTRON_COMPRESS_KAFKA_DATA
                    ? await compress(msg.jsonString)
                    : msg.jsonString

                cdpJobSizeCompressedKb.labels('kafka').observe(value.length / 1024)

                const headers: Record<string, string> = {
                    hogFunctionId: msg.functionId,
                    functionId: msg.functionId,
                    teamId: msg.teamId.toString(),
                }

                await producer
                    .produce({
                        value: Buffer.from(value),
                        key: Buffer.from(msg.id),
                        topic: cyclotronTopic(msg.queue),
                        headers,
                    })
                    .catch((e) => {
                        logger.error('🔄', 'Error producing kafka message', {
                            error: String(e),
                            teamId: msg.teamId,
                            functionId: msg.functionId,
                            payloadSizeKb: value.length / 1024,
                        })

                        throw e
                    })
            })
        )
    }

    public async dequeueInvocations(_invocations: CyclotronJobInvocation[]): Promise<void> {}
    public async heartbeatInvocations(_invocations: CyclotronJobInvocation[]): Promise<void> {}

    public stillOwns(_invocation: CyclotronJobInvocation): Promise<boolean> {
        return Promise.resolve(true)
    }

    public async deferInvocations(
        deferrals: { invocation: CyclotronJobInvocation; scheduledAt: Date }[]
    ): Promise<void> {
        await this.queueInvocations(
            deferrals.map(({ invocation, scheduledAt }) => ({
                ...invocation,
                queueScheduledAt: DateTime.fromJSDate(scheduledAt),
            }))
        )
    }

    public async queueInvocationResults(invocationResults: CyclotronJobInvocationResult[]) {
        const invocations: CyclotronJobInvocation[] = []
        for (const res of invocationResults) {
            if (!res.finished) {
                invocations.push(res.invocation)
            }
        }

        await this.queueInvocations(invocations)
    }

    private getKafkaProducer(): KafkaProducerWrapper {
        if (!this.kafkaProducer) {
            throw new Error('KafkaProducer not initialized')
        }
        return this.kafkaProducer
    }

    private async consumeKafkaBatch(messages: Message[]): Promise<{ backgroundTask: Promise<any> }> {
        if (messages.length === 0) {
            observeConsumedBatch({
                queue: this.queue!,
                source: 'kafka',
                batchSize: 0,
                maxBatchSize: this.consumerBatchSize,
            })
            return await this.consumeBatch!([])
        }

        const invocations: CyclotronJobInvocation[] = []

        for (const message of messages) {
            const rawValue = message.value
            if (!rawValue) {
                throw new Error('Bad message: ' + JSON.stringify(message))
            }

            const decompressedValue = await uncompress(rawValue).catch(() => rawValue)
            const parsed = migrateKafkaCyclotronInvocation(parseJSON(decompressedValue.toString()))
            const invocation: CyclotronJobInvocation = openSealedState(parsed, parsed, this.stateOpener)

            invocation.queueSource = 'kafka'
            invocations.push(invocation)
        }

        observeConsumedBatch({
            queue: this.queue!,
            source: 'kafka',
            batchSize: invocations.length,
            maxBatchSize: this.consumerBatchSize,
        })

        return await this.consumeBatch!(invocations)
    }
}

export function migrateKafkaCyclotronInvocation(invocation: CyclotronJobInvocation): CyclotronJobInvocation {
    const unknownInvocation = invocation as Record<string, any>

    if ('hogFunctionId' in unknownInvocation) {
        unknownInvocation.functionId = unknownInvocation.hogFunctionId
        unknownInvocation.state = {}
        delete unknownInvocation.hogFunctionId

        if ('vmState' in unknownInvocation) {
            unknownInvocation.state.vmState = unknownInvocation.vmState
            delete unknownInvocation.vmState
        }
        if ('globals' in unknownInvocation) {
            unknownInvocation.state.globals = unknownInvocation.globals
            delete unknownInvocation.globals
        }
        if ('timings' in unknownInvocation) {
            unknownInvocation.state.timings = unknownInvocation.timings
            delete unknownInvocation.timings
        }
    }

    return invocation
}

export function serializeInvocation(invocation: CyclotronJobInvocation): CyclotronJobInvocation {
    return {
        id: invocation.id,
        teamId: invocation.teamId,
        functionId: invocation.functionId,
        parentRunId: invocation.parentRunId,
        state: invocation.state,
        queue: invocation.queue,
        queueParameters: invocation.queueParameters,
        queuePriority: invocation.queuePriority,
        queueScheduledAt: invocation.queueScheduledAt,
        queueMetadata: invocation.queueMetadata,
        queueSource: invocation.queueSource,
        sealed: invocation.sealed,
    }
}
