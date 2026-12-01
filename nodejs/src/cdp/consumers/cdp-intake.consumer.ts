import { Message } from 'node-rdkafka'
import { Counter } from 'prom-client'

import { KafkaConsumerInterface, RdKafkaConsumerConfig, createKafkaConsumer } from '~/common/kafka/consumer'
import { parseKafkaHeaders } from '~/common/kafka/consumer/consumer-v1'
import { instrumentFn } from '~/common/tracing/tracing-utils'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'

import { HealthCheckResult, PluginsServerConfig } from '../../types'
import { insertIntakeBatch } from '../intake/intake-batch'
import { RunKind, decodeIntakeMessage } from '../intake/message'
import { CDP_INTAKE_DLQ_OUTPUT } from '../outputs/outputs'
import { CyclotronV2Manager } from '../services/cyclotron-v2'
import { CdpDeadLetterService } from '../services/dead-letter/cdp-dead-letter.service'
import { CYCLOTRON_QUEUE_ROLES } from '../types'
import { EncryptedFields } from '../utils/encryption-utils'
import { CdpConsumerBase, CdpConsumerBaseDeps } from './cdp-base.consumer'

const CLAIM_RETRY = { initialDelayMs: 250, maxElapsedMs: 20_000 }
const ATTEMPT_TIMEOUT_MS = 5_000

const DRAIN_RETRY_MS = { initial: 1_000, max: 5_000 }
const drainStallsCounter = new Counter({
    name: 'cdp_intake_dlq_drain_stalls_total',
    help: 'Drain attempts on the intake dead-letter topic that failed and will retry the same records.',
    labelNames: ['kind'] as const,
})

function isShadowCopy(value: Buffer | null | undefined): boolean {
    try {
        return parseJSON(value?.toString() ?? '')?.shadow === true
    } catch {
        return false
    }
}

const TOPICS: Record<
    RunKind,
    { topicKey: 'CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC' | 'CDP_INTAKE_WORKFLOW_WEBHOOK_TOPIC'; groupId: string }
> = {
    'transactional-email': {
        topicKey: 'CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC',
        groupId: 'cdp-intake-transactional-email-consumer',
    },
    'workflow-webhook': {
        topicKey: 'CDP_INTAKE_WORKFLOW_WEBHOOK_TOPIC',
        groupId: 'cdp-intake-workflow-webhook-consumer',
    },
}

export class CdpIntakeConsumer extends CdpConsumerBase {
    protected name = 'CdpIntakeConsumer'
    private kafkaConsumer: KafkaConsumerInterface
    private drainConsumer?: KafkaConsumerInterface
    private groupId: string
    private cyclotron: CyclotronV2Manager
    private deadLetters: CdpDeadLetterService
    private stateOpener: EncryptedFields

    constructor(
        config: PluginsServerConfig,
        deps: CdpConsumerBaseDeps,
        private kind: RunKind
    ) {
        super(config, deps)
        const { topicKey, groupId } = TOPICS[kind]
        this.name = `CdpIntakeConsumer(${kind})`
        this.groupId = groupId
        this.stateOpener = new EncryptedFields(config.CDP_SEALED_STATE_KEYS)
        this.kafkaConsumer = createKafkaConsumer({ groupId, topic: config[topicKey] }, {
            'auto.offset.reset': 'earliest',
        } as RdKafkaConsumerConfig)
        if (config.CDP_INTAKE_DLQ_DRAIN) {
            this.drainConsumer = createKafkaConsumer(
                { groupId: `${groupId}-dlq-drain`, topic: config.CDP_INTAKE_DLQ_TOPIC },
                { 'auto.offset.reset': 'earliest', 'max.poll.interval.ms': 86_400_000 } as RdKafkaConsumerConfig
            )
        }
        if (!config.CYCLOTRON_NODE_DATABASE_URL) {
            throw new Error('CdpIntakeConsumer needs CYCLOTRON_NODE_DATABASE_URL to insert jobs')
        }
        this.cyclotron = new CyclotronV2Manager({
            pool: {
                dbUrl: config.CYCLOTRON_NODE_DATABASE_URL,
                connectionTimeoutMs: ATTEMPT_TIMEOUT_MS,
            },
            depthLimit: config.CYCLOTRON_SHARD_DEPTH_LIMIT,
            ...CYCLOTRON_QUEUE_ROLES,
        })
        this.deadLetters = new CdpDeadLetterService(config, {
            outputs: this.outputs,
            output: CDP_INTAKE_DLQ_OUTPUT,
            consumerGroup: groupId,
            parseFailuresStallBatch: true,
        })
    }

    public async processBatch(messages: Message[]): Promise<void> {
        await insertIntakeBatch(
            messages,
            {
                cyclotron: this.cyclotron,
                deadLetters: this.deadLetters,
                invocationResults: this.invocationResultsService.invocationResultsRowsService,
                emailStatus: this.invocationResultsService.emailStatusService,
                stateOpener: this.stateOpener,
            },
            { kind: this.kind, claimRetry: CLAIM_RETRY }
        )
    }

    public async drainBatch(messages: Message[]): Promise<void> {
        const replays: Message[] = []
        for (const message of messages) {
            if (parseKafkaHeaders(message.headers).dlq_consumer_group !== this.groupId || isShadowCopy(message.value)) {
                continue
            }
            const decoded = decodeIntakeMessage(message.value)
            if (decoded.status !== 'decoded') {
                throw new Error(`Dead letter at offset ${message.offset} still fails: ${decoded.reason}`)
            }
            replays.push(message)
        }
        await this.processBatch(replays)
    }

    public override async start(): Promise<void> {
        await super.start()
        await this.deadLetters.checkTopic()
        await this.cyclotron.connect()
        await this.kafkaConsumer.connect(async (messages) => {
            return await instrumentFn(`cdpIntakeConsumer.${this.kind}.handleEachBatch`, async () => {
                await this.processBatch(messages)
                return { backgroundTask: Promise.resolve() }
            })
        })
        await this.drainConsumer?.connect(async (messages) => {
            return await instrumentFn(`cdpIntakeConsumer.${this.kind}.handleEachDrainBatch`, async () => {
                await this.drainUntilDone(messages)
                return { backgroundTask: Promise.resolve() }
            })
        })
    }

    private async drainUntilDone(messages: Message[]): Promise<void> {
        for (let delayMs = DRAIN_RETRY_MS.initial; ; delayMs = Math.min(delayMs * 2, DRAIN_RETRY_MS.max)) {
            try {
                return await this.drainBatch(messages)
            } catch (error) {
                if (this.isStopping) {
                    throw error
                }
                drainStallsCounter.labels({ kind: this.kind }).inc()
                logger.error('[CdpIntake] A drain batch failed, so the drain holds and retries it', {
                    kind: this.kind,
                    delayMs,
                    error: error instanceof Error ? error.message : String(error),
                })
                await new Promise((resolve) => setTimeout(resolve, delayMs))
                if (this.isStopping) {
                    throw error
                }
            }
        }
    }

    public override async stop(): Promise<void> {
        this.isStopping = true
        await Promise.all([this.kafkaConsumer.disconnect(), this.drainConsumer?.disconnect()])
        await this.cyclotron.disconnect()
        await super.stop()
    }

    public isHealthy(): HealthCheckResult {
        return this.kafkaConsumer.isHealthy()
    }
}
