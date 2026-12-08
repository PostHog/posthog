import { Counter } from 'prom-client'
import { validate as isUuid, version as uuidVersion } from 'uuid'

import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { logger } from '~/common/utils/logger'
import { PromiseScheduler } from '~/common/utils/promise-scheduler'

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

// Only email_status_events keeps these, so they never replace a delivery status.
export type EmailEngagementStatus = 'opened' | 'clicked'

export type EmailStatus = EmailDeliveryStatus | EmailEngagementStatus

export type EmailStatusReason =
    // A bounce type, in the words the `$bounce_type` event property uses.
    | 'hard'
    | 'soft'
    | 'unknown'
    // A failed send. The provider rejected the email, or the send could not be made.
    | 'provider_error'
    // The provider refused the email after it accepted the send, for example because it found a virus.
    | 'provider_rejected'
    // A send that was skipped.
    | RefusedSendReason
    // A sent email that went out with open and click tracking off, so it never records an open or a click. It and
    // `clicks_untracked` are the only reasons a `sent` row carries, so a reader must not show them as a failure.
    | 'untracked'
    | 'clicks_untracked'
    // A run that was canceled before it finished.
    | 'canceled'
    // A run whose workflow or team no longer exists when it is dequeued.
    | 'workflow_unavailable'
    // A run that failed. The reason is the `error_kind` that hog_invocation_results stores for the
    // run, for example `hog_error` or `timeout`.
    | (string & {})

export type EmailSkipReason =
    | 'recipient_suppressed'
    | 'sending_paused'
    | 'sending_suspended'
    | 'recipient_unreachable'
    | 'missing_recipient'
    | 'recipient_opted_out'
    | 'frequency_capped'

export type RefusedSendReason = EmailSkipReason | 'transactional_email_paused' | 'sandbox_recipient_not_member'

// The rank is the high part of `version`, so a message's status only moves forward in the
// ReplacingMergeTree, whatever order the rows arrive in. `failed` ranks below `sent` so that a
// successful rerun of the same invocation replaces the failed attempt. The gaps let a failure take the
// rank between two statuses. Never renumber a rank, because rows already written keep their versions.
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

// A run that fails on its email step fails after the step recorded why, for example
// `provider_error`. The run's own failure ranks lower, so it never replaces that reason.
const RUN_FAILED_RANK = 1n

// A provider rejection comes after the provider accepted the send, so it must replace `sent`. The
// provider never delivers a rejected email, so `delivered` and later statuses still rank above it.
const PROVIDER_REJECTED_RANK = 4n

// 2^48 ms is past the year 10000, so the status time never reaches into the rank bits.
const STATUS_AT_BITS = 48n

// How long a flush waits for its rows. See `flush`.
const EMAIL_STATUS_FLUSH_MAX_WAIT_MS = 1000
const EMAIL_STATUS_STOP_MAX_WAIT_MS = 10_000

async function waitWithinBudget(promise: Promise<unknown>, timeoutMs: number): Promise<boolean> {
    if (timeoutMs <= 0) {
        return false
    }
    let timer: NodeJS.Timeout | undefined
    const timedOut = new Promise<boolean>((resolve) => {
        timer = setTimeout(() => resolve(false), timeoutMs)
        timer.unref()
    })
    try {
        return await Promise.race([promise.then(() => true), timedOut])
    } finally {
        clearTimeout(timer)
    }
}

// The send API answers a refusal without waiting for its rows, so slow broker acknowledgements could otherwise
// pile refusal rows into the producer queue that every status row on the pod shares. 50 full batches of 100.
const MAX_REFUSED_SENDS_IN_FLIGHT = 5000

const UUID_REGEX = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export interface EmailStatusRow {
    team_id: number
    message_id: string
    status: EmailStatus
    // A decimal string, because the value is past Number.MAX_SAFE_INTEGER. ClickHouse parses it as UInt64.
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
    // The hog flow invocation id, which the transactional email API returns as `message_id`.
    messageId: string
    status: EmailStatus
    reason?: EmailStatusReason
    // When the status changed. Defaults to now.
    statusAt?: Date
    // The run's trigger event time. Only a keyed message id, which holds no time, needs it.
    messageCreatedAt?: Date
    // A failure of the whole run rather than of the email step.
    runOutcome?: boolean
    recipient?: string
    functionId?: string
    sendingDomain?: string
    scheduledAt?: Date
    // The id SES gave the email. A reply names it in In-Reply-To, which ties the reply to this send.
    providerMessageId?: string
}

const isoMicroseconds = (date: Date): string => {
    // ClickHouse DateTime64(6) accepts 'YYYY-MM-DD HH:MM:SS.ffffff'.
    return date.toISOString().replace('T', ' ').replace('Z', '000')
}

// A UUIDT starts with its creation time as 48 bits of Unix milliseconds.
export const uuidtCreatedAt = (messageId: string): Date => {
    if (!UUID_REGEX.test(messageId)) {
        throw new Error('message id is not a UUID')
    }
    return new Date(parseInt(messageId.slice(0, 8) + messageId.slice(9, 13), 16))
}

// A keyed send's id is uuidv5(team, scope, key), so every retry of a key gets the same id. That id holds no time.
// A UUIDT reads as version 5 only once its per-millisecond series passes 0x5000, which takes one process minting
// 20,480 ids within a single millisecond.
export const isKeyedMessageId = (messageId: string): boolean => isUuid(messageId) && uuidVersion(messageId) === 5

export const messageCreatedAtOf = (event: { timestamp?: unknown } | null | undefined): Date | undefined => {
    const createdAt = typeof event?.timestamp === 'string' ? new Date(event.timestamp) : undefined
    return createdAt && !Number.isNaN(createdAt.getTime()) ? createdAt : undefined
}

// Matches EMAIL_STATUS_TTL_DAYS in products/messaging/backend/models/email_status_sql.py.
const EMAIL_STATUS_TTL_MS = 31 * 24 * 60 * 60 * 1000
export const MESSAGE_CREATED_AT_MAX_AHEAD_MS = 60 * 60 * 1000

// Every row of a message must carry the same created_at, so the rows share a partition and the email log can
// group them. A keyed row without its carried time is refused rather than dated by the clock.
const messageCreatedAt = ({ messageId, messageCreatedAt }: EmailStatusUpdate): Date => {
    if (!isKeyedMessageId(messageId)) {
        return uuidtCreatedAt(messageId)
    }
    if (!messageCreatedAt || Number.isNaN(messageCreatedAt.getTime())) {
        throw new Error('keyed message id has no creation time')
    }
    // The carried time can come from an unsigned SES tag, and it picks the row's partition and TTL.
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

// A transactional email run is triggered by the synthetic event that the transactional email API creates.
export const isTransactionalEmailSend = (invocation: CyclotronJobInvocationHogFunction): boolean =>
    invocation.state?.globals?.event?.event === TRANSACTIONAL_EMAIL_EVENT

export const isTransactionalEmailRun = (invocation: CyclotronJobInvocation): boolean =>
    'hogFlow' in invocation && invocation.state?.event?.event === TRANSACTIONAL_EMAIL_EVENT

// A dequeued job has no `hogFlow` yet, so only its state says which event triggered it.
export const jobTriggerEvent = (job: CyclotronJobInvocation): { event?: string; timestamp?: unknown } | undefined =>
    (job.state as { event?: { event?: string; timestamp?: unknown } } | null)?.event

const isTransactionalEmailJob = (job: CyclotronJobInvocation): boolean =>
    jobTriggerEvent(job)?.event === TRANSACTIONAL_EMAIL_EVENT

const unavailableRunUpdate = (job: CyclotronJobInvocation): EmailStatusUpdate => ({
    teamId: job.teamId,
    messageId: job.id,
    status: 'failed',
    reason: 'workflow_unavailable',
    runOutcome: true,
    messageCreatedAt: messageCreatedAtOf(jobTriggerEvent(job)),
})

/**
 * Records each status change of a transactional email for the email_status ClickHouse table.
 *
 * Rows are buffered by `queue` and produced by `flush`. Both are best-effort and never throw:
 * a status row that cannot be written is logged and counted, and the send it describes goes on.
 */
export class EmailStatusService {
    private queuedMessages: { rows: EmailStatusRow[]; refusedTeamId?: number }[] = []
    private refusedSendsInFlight = 0
    private refusedSendsInFlightByTeam = new Map<number, number>()
    private readonly pendingProduces = new PromiseScheduler()

    constructor(
        private outputs: IngestionOutputs<EmailStatusOutput>,
        private config: { EMAIL_STATUS_ENABLED: boolean },
        private maxFlushWaitMs = EMAIL_STATUS_FLUSH_MAX_WAIT_MS,
        private maxRefusedSendsInFlight = MAX_REFUSED_SENDS_IN_FLIGHT,
        private maxStopWaitMs = EMAIL_STATUS_STOP_MAX_WAIT_MS
    ) {}

    queue(update: EmailStatusUpdate): void {
        if (!this.config.EMAIL_STATUS_ENABLED) {
            return
        }
        const row = this.build(update)
        if (row) {
            this.queuedMessages.push({ rows: [row] })
        }
    }

    private build(update: EmailStatusUpdate): EmailStatusRow | undefined {
        try {
            return buildEmailStatusRow(update)
        } catch (error) {
            counterEmailStatusWriteFailed.inc({ status: update.status })
            logger.error('⚠️', 'failed to build an email status row', {
                error: String(error),
                team_id: update.teamId,
                message_id: update.messageId,
                status: update.status,
            })
            return undefined
        }
    }

    // A skipped send has no later status, so it is recorded as failed. Otherwise the message stays
    // queued, and the caller never learns that the email did not go out.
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

    // The send API refuses these sends before it queues a run, so no worker records them. The log lists a send only
    // when it has a queued row, so the send gets a queued row and a failed row that says why it did not go out. Both
    // rows go in one Kafka message, which ClickHouse reads as two JSONEachRow rows, so they land together or not at
    // all and a refused send never shows as queued.
    // Refusals the log listed before the cap existed are not `capped`, so their rows never wait on another project.
    // One project gets a tenth of the slots, so a broker stall needs many projects refused in bulk to fill them.
    queueRefusedSend(send: {
        teamId: number
        messageId: string
        recipient: string
        functionId: string
        reason: RefusedSendReason
        messageCreatedAt: Date | undefined
        capped: boolean
    }): 'queued' | 'dropped' {
        if (!this.config.EMAIL_STATUS_ENABLED) {
            return 'queued'
        }
        const teamInFlight = this.refusedSendsInFlightByTeam.get(send.teamId) ?? 0
        if (
            send.capped &&
            (this.refusedSendsInFlight >= this.maxRefusedSendsInFlight ||
                teamInFlight >= Math.max(1, Math.floor(this.maxRefusedSendsInFlight / 10)))
        ) {
            counterEmailStatusWriteFailed.inc({ status: 'failed' })
            counterEmailStatusWriteFailed.inc({ status: 'queued' })
            return 'dropped'
        }
        const { reason, capped, ...fields } = send
        const update = { ...fields, statusAt: new Date() }
        const failed = this.build({ ...update, status: 'failed', reason })
        const queued = failed && this.build({ ...update, status: 'queued' })
        if (failed && queued) {
            if (capped) {
                this.queuedMessages.push({ rows: [failed, queued], refusedTeamId: send.teamId })
                this.refusedSendsInFlight++
                this.refusedSendsInFlightByTeam.set(send.teamId, teamInFlight + 1)
            } else {
                this.queuedMessages.push({ rows: [failed, queued] })
            }
        }
        return 'queued'
    }

    // A run that fails or is canceled before its email step never reaches the email service, so the
    // run's outcome is the email's. A failed row is written even when the email went out or failed
    // earlier in the run, because a run failure ranks below both and so never replaces them.
    queueInvocationResults(results: CyclotronJobInvocationResult[]): void {
        for (const result of results) {
            if (!(result.error || result.canceled) || !isTransactionalEmailRun(result.invocation)) {
                continue
            }
            this.queue({
                teamId: result.invocation.teamId,
                messageId: result.invocation.id,
                status: 'failed',
                // Same precedence as the lifecycle row in hog_invocation_results: an error wins over a cancel.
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

    // A job whose workflow or team is gone is dropped without a result, so nothing else records it.
    queueUnavailableRun(job: CyclotronJobInvocation): void {
        if (!isTransactionalEmailJob(job)) {
            return
        }
        this.queue(unavailableRunUpdate(job))
    }

    async recordUnavailableRun(job: CyclotronJobInvocation): Promise<boolean> {
        if (!this.config.EMAIL_STATUS_ENABLED || !isTransactionalEmailJob(job)) {
            return true
        }
        const row = this.build(unavailableRunUpdate(job))
        return row ? await this.produce([row]) : true
    }

    private dispatchQueuedMessages(): Promise<void> | null {
        if (this.queuedMessages.length === 0) {
            return null
        }
        const messages = this.queuedMessages
        this.queuedMessages = []
        return this.pendingProduces.schedule(
            Promise.all(
                messages.map(async ({ rows, refusedTeamId }) => {
                    try {
                        await this.produce(rows)
                    } finally {
                        if (refusedTeamId !== undefined) {
                            this.releaseRefusedSend(refusedTeamId)
                        }
                    }
                })
            ).then(() => undefined)
        )
    }

    async stop(): Promise<void> {
        const deadline = performance.now() + this.maxStopWaitMs
        while (this.queuedMessages.length > 0 || this.pendingProduces.promises.size > 0) {
            void this.dispatchQueuedMessages()
            if (this.pendingProduces.promises.size === 0) {
                break
            }
            const remainingMs = deadline - performance.now()
            const settled = await waitWithinBudget(this.pendingProduces.waitForAllSettled(), remainingMs)
            if (!settled && this.pendingProduces.promises.size > 0) {
                logger.warn('⚠️', 'email status stop drain deadline passed with produces still in flight', {
                    pending: this.pendingProduces.promises.size,
                })
                break
            }
        }
    }

    // The caller waits at most `maxFlushWaitMs`, and rows still in flight are produced in the background.
    // A stalled produce then cannot hold up the send API's reply, the SES webhook, or a worker batch past
    // its timeout. The status API already documents that a status can arrive a few seconds late.
    async flush(): Promise<void> {
        const pending = this.dispatchQueuedMessages()
        if (!pending) {
            return
        }
        await waitWithinBudget(pending, this.maxFlushWaitMs)
    }

    private releaseRefusedSend(teamId: number): void {
        this.refusedSendsInFlight--
        const teamInFlight = (this.refusedSendsInFlightByTeam.get(teamId) ?? 1) - 1
        if (teamInFlight > 0) {
            this.refusedSendsInFlightByTeam.set(teamId, teamInFlight)
        } else {
            this.refusedSendsInFlightByTeam.delete(teamId)
        }
    }

    private async produce(rows: EmailStatusRow[]): Promise<boolean> {
        const [{ message_id }] = rows
        try {
            await this.outputs.produce(EMAIL_STATUS_OUTPUT, {
                // Keyed by message so all rows of a message go to the same partition.
                key: Buffer.from(message_id),
                value: Buffer.from(rows.map((row) => JSON.stringify(row)).join('\n')),
            })
            for (const row of rows) {
                counterEmailStatusRowsProduced.inc({ status: row.status, reason: row.reason })
            }
            return true
        } catch {
            for (const row of rows) {
                counterEmailStatusWriteFailed.inc({ status: row.status })
            }
            return false
        }
    }
}
