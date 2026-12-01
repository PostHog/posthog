import { Counter } from 'prom-client'
import { setTimeout as delay } from 'timers/promises'
import { validate as isUuid, version as uuidVersion } from 'uuid'

import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { logger } from '~/common/utils/logger'

import { EMAIL_STATUS_OUTPUT, EmailStatusOutput } from '../../outputs/outputs'
import { CyclotronJobInvocation, CyclotronJobInvocationHogFunction, CyclotronJobInvocationResult } from '../../types'
import { TRANSACTIONAL_EMAIL_EVENT } from '../hogflows/hogflow-sensitivity'
import { classifyError } from '../monitoring/hog-invocation-results.service'

const counterEmailStatusRowsProduced = new Counter({
    name: 'cdp_email_status_rows_produced',
    help: 'Transactional email status rows produced to the email_status Kafka topic, by status and reason. The reason is empty for a status without one, a skip reason or a run error kind for failed, the bounce type for bounced, untracked for a sent email with open and click tracking off, and clicks_untracked for one with only click tracking off.',
    labelNames: ['status', 'reason'],
})

const counterEmailStatusWriteFailed = new Counter({
    name: 'cdp_email_status_write_failed',
    help: 'Transactional email status rows dropped because they could not be built or produced. The send is never affected.',
    labelNames: ['status'],
})

export type EmailDeliveryStatus =
    | 'scheduled'
    | 'queued'
    | 'canceled'
    | 'failed'
    | 'sent'
    | 'delivered'
    | 'bounced'
    | 'complained'

export type EmailEngagementStatus = 'opened' | 'clicked'

export type EmailStatus = EmailDeliveryStatus | EmailEngagementStatus

export type EmailStatusReason =
    | 'hard'
    | 'soft'
    | 'unknown'
    | 'provider_error'
    | 'provider_rejected'
    | EmailSkipReason
    | 'untracked'
    | 'clicks_untracked'
    | 'canceled'
    | 'workflow_unavailable'
    | (string & {})

export type EmailSkipReason =
    | 'recipient_suppressed'
    | 'sending_paused'
    | 'sending_suspended'
    | 'recipient_unreachable'
    | 'missing_recipient'
    | 'recipient_opted_out'
    | 'frequency_capped'

const STATUS_RANK: Record<EmailStatus, bigint> = {
    scheduled: 0n,
    queued: 0n,
    canceled: 1n,
    failed: 2n,
    sent: 3n,
    delivered: 5n,
    bounced: 6n,
    complained: 7n,
    opened: 8n,
    clicked: 9n,
}

const RUN_FAILED_RANK = 1n

const PROVIDER_REJECTED_RANK = 4n

const STATUS_AT_BITS = 48n

const EMAIL_STATUS_FLUSH_MAX_WAIT_MS = 1000

const UUID_REGEX = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export interface EmailStatusRow {
    team_id: number
    message_id: string
    status: EmailStatus
    version: string
    created_at: string
    status_at: string
    reason: string
    recipient: string
    function_id: string
    sending_domain: string
    scheduled_at?: string
    provider_message_id?: string
}

export interface EmailStatusUpdate {
    teamId: number
    messageId: string
    status: EmailStatus
    reason?: EmailStatusReason
    statusAt?: Date
    messageCreatedAt?: Date
    runOutcome?: boolean
    recipient?: string
    functionId?: string
    sendingDomain?: string
    scheduledAt?: Date
    providerMessageId?: string
}

const isoMicroseconds = (date: Date): string => {
    return date.toISOString().replace('T', ' ').replace('Z', '000')
}

export const uuidtCreatedAt = (messageId: string): Date => {
    if (!UUID_REGEX.test(messageId)) {
        throw new Error('message id is not a UUID')
    }
    return new Date(parseInt(messageId.slice(0, 8) + messageId.slice(9, 13), 16))
}

export const isKeyedMessageId = (messageId: string): boolean => isUuid(messageId) && uuidVersion(messageId) === 5

export const messageCreatedAtOf = (event: { timestamp?: unknown } | null | undefined): Date | undefined => {
    const createdAt = typeof event?.timestamp === 'string' ? new Date(event.timestamp) : undefined
    return createdAt && !Number.isNaN(createdAt.getTime()) ? createdAt : undefined
}

const EMAIL_STATUS_TTL_MS = 31 * 24 * 60 * 60 * 1000
export const MESSAGE_CREATED_AT_MAX_AHEAD_MS = 60 * 60 * 1000

const messageCreatedAt = ({ messageId, messageCreatedAt }: EmailStatusUpdate): Date => {
    if (!isKeyedMessageId(messageId)) {
        return uuidtCreatedAt(messageId)
    }
    if (!messageCreatedAt || Number.isNaN(messageCreatedAt.getTime())) {
        throw new Error('keyed message id has no creation time')
    }
    const ageMs = Date.now() - messageCreatedAt.getTime()
    if (ageMs > EMAIL_STATUS_TTL_MS || ageMs < -MESSAGE_CREATED_AT_MAX_AHEAD_MS) {
        throw new Error('keyed message creation time is outside the status tables window')
    }
    return messageCreatedAt
}

export const buildEmailStatusRow = (update: EmailStatusUpdate): EmailStatusRow => {
    const statusAt = update.statusAt && !Number.isNaN(update.statusAt.getTime()) ? update.statusAt : new Date()
    const rank =
        update.status !== 'failed'
            ? STATUS_RANK[update.status]
            : update.runOutcome
              ? RUN_FAILED_RANK
              : update.reason === 'provider_rejected'
                ? PROVIDER_REJECTED_RANK
                : STATUS_RANK.failed
    const version = (rank << STATUS_AT_BITS) + BigInt(statusAt.getTime())
    return {
        team_id: update.teamId,
        message_id: update.messageId,
        status: update.status,
        version: version.toString(),
        created_at: isoMicroseconds(messageCreatedAt(update)),
        status_at: isoMicroseconds(statusAt),
        reason: update.reason ?? '',
        recipient: update.recipient ?? '',
        function_id: update.functionId ?? '',
        sending_domain: update.sendingDomain ?? '',
        ...(update.scheduledAt && { scheduled_at: isoMicroseconds(update.scheduledAt) }),
        ...(update.providerMessageId && { provider_message_id: update.providerMessageId }),
    }
}

export const isTransactionalEmailSend = (invocation: CyclotronJobInvocationHogFunction): boolean =>
    invocation.state?.globals?.event?.event === TRANSACTIONAL_EMAIL_EVENT

export const isTransactionalEmailRun = (invocation: CyclotronJobInvocation): boolean =>
    'hogFlow' in invocation && invocation.state?.event?.event === TRANSACTIONAL_EMAIL_EVENT

export const jobTriggerEvent = (job: CyclotronJobInvocation): { event?: string; timestamp?: unknown } | undefined =>
    (job.state as { event?: { event?: string; timestamp?: unknown } } | null)?.event

const isTransactionalEmailJob = (job: CyclotronJobInvocation): boolean =>
    jobTriggerEvent(job)?.event === TRANSACTIONAL_EMAIL_EVENT

export class EmailStatusService {
    private queuedRows: EmailStatusRow[] = []

    constructor(
        private outputs: IngestionOutputs<EmailStatusOutput>,
        private config: { EMAIL_STATUS_ENABLED: boolean },
        private maxFlushWaitMs = EMAIL_STATUS_FLUSH_MAX_WAIT_MS
    ) {}

    queue(update: EmailStatusUpdate): void {
        if (!this.config.EMAIL_STATUS_ENABLED) {
            return
        }
        try {
            this.queuedRows.push(buildEmailStatusRow(update))
        } catch (error) {
            counterEmailStatusWriteFailed.inc({ status: update.status })
            logger.error('⚠️', 'failed to build an email status row', {
                error: String(error),
                team_id: update.teamId,
                message_id: update.messageId,
                status: update.status,
            })
        }
    }

    queueSkippedSend(invocation: CyclotronJobInvocationHogFunction, reason: EmailSkipReason, isTest: boolean): void {
        if (isTest || !isTransactionalEmailSend(invocation)) {
            return
        }
        this.queue({
            teamId: invocation.teamId,
            messageId: invocation.id,
            status: 'failed',
            reason,
            messageCreatedAt: messageCreatedAtOf(invocation.state.globals.event),
        })
    }

    queueRefusedSend(send: {
        teamId: number
        messageId: string
        recipient: string
        functionId: string
        reason: EmailSkipReason
        messageCreatedAt: Date | undefined
    }): void {
        const { reason, ...row } = send
        this.queue({ ...row, status: 'queued' })
        this.queue({ ...row, status: 'failed', reason })
    }

    queueInvocationResults(results: CyclotronJobInvocationResult[]): void {
        for (const result of results) {
            if (!(result.error || result.canceled) || !isTransactionalEmailRun(result.invocation)) {
                continue
            }
            this.queue({
                teamId: result.invocation.teamId,
                messageId: result.invocation.id,
                status: 'failed',
                reason: result.error ? classifyError(result.error).kind : 'canceled',
                runOutcome: true,
                messageCreatedAt: messageCreatedAtOf(result.invocation.state?.event),
            })
        }
    }

    queueFailedJob(job: CyclotronJobInvocation, reason: EmailStatusReason): void {
        if (!isTransactionalEmailJob(job)) {
            return
        }
        this.queue({
            teamId: job.teamId,
            messageId: job.id,
            status: 'failed',
            reason,
            messageCreatedAt: messageCreatedAtOf(jobTriggerEvent(job)),
        })
    }

    queueUnavailableRun(job: CyclotronJobInvocation): void {
        if (!isTransactionalEmailJob(job)) {
            return
        }
        this.queue({
            teamId: job.teamId,
            messageId: job.id,
            status: 'failed',
            reason: 'workflow_unavailable',
            runOutcome: true,
            messageCreatedAt: messageCreatedAtOf(jobTriggerEvent(job)),
        })
    }

    async stop(): Promise<void> {
        return Promise.resolve()
    }

    async flush(): Promise<void> {
        if (this.queuedRows.length === 0) {
            return
        }
        const rows = this.queuedRows
        this.queuedRows = []
        await Promise.race([this.produce(rows), delay(this.maxFlushWaitMs, undefined, { ref: false })])
    }

    private async produce(rows: EmailStatusRow[]): Promise<void> {
        await Promise.all(
            rows.map(async (row) => {
                try {
                    await this.outputs.produce(EMAIL_STATUS_OUTPUT, {
                        key: Buffer.from(row.message_id),
                        value: Buffer.from(JSON.stringify(row)),
                    })
                    counterEmailStatusRowsProduced.inc({ status: row.status, reason: row.reason })
                } catch (error) {
                    counterEmailStatusWriteFailed.inc({ status: row.status })
                    logger.error('⚠️', 'failed to produce an email status row', {
                        error: String(error),
                        team_id: row.team_id,
                        message_id: row.message_id,
                        status: row.status,
                    })
                }
            })
        )
    }
}
