import { Message } from 'node-rdkafka'
import { Counter } from 'prom-client'
import { ZodError } from 'zod'

import { KafkaConsumerInterface, createKafkaConsumer } from '~/common/kafka/consumer'
import { RedisClientPipeline, RedisPipelineResults } from '~/common/redis/redis-v2'
import { instrumentFn } from '~/common/tracing/tracing-utils'
import { parseJSON } from '~/common/utils/json-parse'
import { logger, serializeError } from '~/common/utils/logger'

import { HealthCheckResult, PluginsServerConfig } from '../../types'
import { sesQueuedNotificationsCounter } from '../services/messaging/email-tracking.service'
import { SES_NOTIFICATIONS_PER_BATCH } from '../services/messaging/helpers/ses'
import { SnsEnvelope, parseSnsEnvelope } from '../services/messaging/helpers/sns-envelope'
import { CdpConsumerBase, CdpConsumerBaseDeps } from './cdp-base.consumer'
import { counterParseError } from './metrics'

type SkipReason = 'unparseable' | 'not_an_sns_envelope' | 'invalid_ses_event' | 'rejected'

const SES_NOTIFICATIONS_IN_FLIGHT = 10

const sesNotificationRecordedKey = (snsMessageId: string): string =>
    `@posthog/ses-notification-recorded/${snsMessageId}`
const WORKFLOW_EMAIL_HEALTH_LONGEST_WINDOW_SECONDS = 24 * 60 * 60
const SES_NOTIFICATION_DEFAULT_TTL_SECONDS = 60 * 60
const SES_HEALTH_NOTIFICATION_TTL_SECONDS = WORKFLOW_EMAIL_HEALTH_LONGEST_WINDOW_SECONDS + 60 * 60
const SES_NOTIFICATION_RECORDED_DEADLINE_MS = 500

const recordedTtlSeconds = (envelope: SnsEnvelope): number => {
    if (envelope.Type === 'Notification') {
        try {
            const event: unknown = parseJSON(envelope.Message)
            if (
                event &&
                typeof event === 'object' &&
                'eventType' in event &&
                (event.eventType === 'Bounce' || event.eventType === 'Complaint')
            ) {
                return SES_HEALTH_NOTIFICATION_TTL_SECONDS
            }
        } catch {}
    }
    return SES_NOTIFICATION_DEFAULT_TTL_SECONDS
}

type QueuedNotification = { message: Message } & (
    | { envelope: SnsEnvelope; ttlSeconds: number }
    | { parseError: 'unparseable' | 'not_an_sns_envelope' }
)

const parseQueuedNotification = (message: Message): QueuedNotification => {
    try {
        const envelope = parseSnsEnvelope(message.value?.toString() ?? '')
        return { message, envelope, ttlSeconds: recordedTtlSeconds(envelope) }
    } catch (error) {
        return { message, parseError: error instanceof ZodError ? 'not_an_sns_envelope' : 'unparseable' }
    }
}

const sesRecordedMarksUnavailableCounter = new Counter({
    name: 'email_tracking_ses_recorded_marks_unavailable_total',
    help: 'Batches whose recorded-notification marks Redis could not read or write in full, so a redelivery can count again',
    labelNames: ['operation'],
})

type RecordedMark = { id: string; ttlSeconds: number }
type BatchMarks = { skip: Set<string>; recorded: RecordedMark[] }

export class CdpSesWebhooksConsumer extends CdpConsumerBase {
    protected name = 'CdpSesWebhooksConsumer'
    private kafkaConsumer: KafkaConsumerInterface

    constructor(config: PluginsServerConfig, deps: CdpConsumerBaseDeps) {
        super(config, deps)
        this.kafkaConsumer = createKafkaConsumer({
            groupId: 'cdp-ses-webhooks-consumer',
            topic: config.CDP_SES_WEBHOOKS_TOPIC,
            fetchBatchSize: SES_NOTIFICATIONS_PER_BATCH,
        })
    }

    public async processBatch(messages: Message[]): Promise<void> {
        const notifications = messages.map(parseQueuedNotification)
        const marks: BatchMarks = { skip: await this.recordedEarlier(notifications), recorded: [] }
        let next = 0
        const errors: unknown[] = []
        const recordNext = async (): Promise<void> => {
            while (next < notifications.length && errors.length === 0) {
                const notification = notifications[next++]
                const { message } = notification
                try {
                    const skipReason = await this.record(notification, marks)
                    if (skipReason) {
                        logger.error('[CdpSesWebhooksConsumer] Skipping an SES notification that can never record', {
                            topic: message.topic,
                            partition: message.partition,
                            offset: message.offset,
                            reason: skipReason,
                        })
                        sesQueuedNotificationsCounter.inc({ stage: 'skipped' })
                    }
                } catch (error) {
                    errors.push(error)
                }
            }
        }
        await Promise.all(Array.from({ length: SES_NOTIFICATIONS_IN_FLIGHT }, recordNext))
        try {
            await this.emailTrackingService.flush()
        } catch (error) {
            if (errors.length === 0) {
                throw error
            }
            logger.error('[CdpSesWebhooksConsumer] Failed to flush a failed batch', { error: serializeError(error) })
            throw errors[0]
        }
        await this.markRecorded(marks.recorded)
        if (errors.length > 0) {
            throw errors[0]
        }
    }

    private async record(notification: QueuedNotification, marks: BatchMarks): Promise<SkipReason | null> {
        if ('parseError' in notification) {
            counterParseError.labels({ error: 'unparseable_ses_notification' }).inc()
            return notification.parseError
        }
        const { message, envelope, ttlSeconds } = notification
        if (marks.skip.has(envelope.MessageId)) {
            sesQueuedNotificationsCounter.inc({ stage: 'redelivered' })
            return null
        }
        marks.skip.add(envelope.MessageId)
        try {
            const recording = await this.emailTrackingService.recordQueuedSesNotification(envelope)
            if (recording.outcome !== 'recorded') {
                return 'rejected'
            }
            marks.recorded.push({ id: envelope.MessageId, ttlSeconds })
            return null
        } catch (error) {
            if (error instanceof ZodError) {
                return 'invalid_ses_event'
            }
            logger.error('[CdpSesWebhooksConsumer] Failed to record an SES notification, so the batch fails', {
                topic: message.topic,
                partition: message.partition,
                offset: message.offset,
                error: serializeError(error),
            })
            sesQueuedNotificationsCounter.inc({ stage: 'failed' })
            throw error
        }
    }

    private async recordedEarlier(notifications: QueuedNotification[]): Promise<Set<string>> {
        const refreshes = new Map<string, number>()
        for (const notification of notifications) {
            if (
                'envelope' in notification &&
                notification.message.key?.toString() === notification.envelope.MessageId
            ) {
                refreshes.set(notification.envelope.MessageId, notification.ttlSeconds)
            }
        }
        if (refreshes.size === 0) {
            return new Set()
        }
        const results = await this.recordedMarksPipeline('read', (pipeline) => {
            for (const [id, ttlSeconds] of refreshes) {
                pipeline.getex(sesNotificationRecordedKey(id), 'EX', ttlSeconds)
            }
        })
        return new Set([...refreshes.keys()].filter((_, index) => results?.[index]?.[1] != null))
    }

    private async markRecorded(marks: RecordedMark[]): Promise<void> {
        if (marks.length === 0) {
            return
        }
        await this.recordedMarksPipeline('write', (pipeline) => {
            for (const { id, ttlSeconds } of marks) {
                pipeline.set(sesNotificationRecordedKey(id), '1', 'EX', ttlSeconds)
            }
        })
    }

    private async recordedMarksPipeline(
        operation: 'read' | 'write',
        addCommands: (pipeline: RedisClientPipeline) => void
    ): Promise<RedisPipelineResults | null> {
        const results = await this.redis
            .usePipeline(
                {
                    name: `ses-notification-recorded-${operation}`,
                    failOpen: true,
                    deadlineMs: SES_NOTIFICATION_RECORDED_DEADLINE_MS,
                },
                addCommands
            )
            .catch(() => null)
        if (results === null || results.some(([error]) => error)) {
            sesRecordedMarksUnavailableCounter.inc({ operation })
        }
        return results
    }

    public override async start(): Promise<void> {
        await super.start()
        await this.kafkaConsumer.connect(async (messages) => {
            return await instrumentFn('cdpSesWebhooksConsumer.handleEachBatch', async () => {
                await this.processBatch(messages)
                return { backgroundTask: Promise.resolve() }
            })
        })
    }

    public override async stop(): Promise<void> {
        await this.kafkaConsumer.disconnect()
        await super.stop()
    }

    public isHealthy(): HealthCheckResult {
        return this.kafkaConsumer.isHealthy()
    }
}
