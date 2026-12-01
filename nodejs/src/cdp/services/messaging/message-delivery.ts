import { Pool, PoolClient, QueryResult, QueryResultRow } from 'pg'
import { Counter } from 'prom-client'
import { v4 as uuidv4 } from 'uuid'

import { logger } from '~/common/utils/logger'

import { PoolSlots } from '../cyclotron-v2/pool-slots'
import { SesSendOutcome } from './ses-transport'

export type DeliveryMode = 'off' | 'shadow' | 'enforce'

export type DeliveryCarry = { unsentTokens?: string[]; notAttemptedRetries?: number }

export type MessageDeliveryAttempt = {
    messageId: string
    teamId: number
    jobId: string
    lockId: string
    callDeadlineAt: Date
    claimTimeoutMs: number
    carry?: DeliveryCarry
}

export type DeliveryResult =
    | { kind: 'attempted'; outcome: SesSendOutcome; carry?: DeliveryCarry }
    | { kind: 'already_sent'; providerMessageId: string | null }
    | { kind: 'already_settled'; state: 'failed'; reason: string | null }
    | { kind: 'already_settled'; state: 'unknown'; byObserver?: true }
    | { kind: 'not_attempted'; reason: 'job_lost' }
    | { kind: 'not_attempted'; reason: 'in_flight' | 'claim_failed'; retryAt: Date; carry: DeliveryCarry }
    | { kind: 'not_attempted'; reason: 'retries_exhausted' }

export type ProviderCall = () => Promise<SesSendOutcome>

export type MessageDeliveryOptions = {
    pool: Pool
    modeOf: (teamId: number) => DeliveryMode
    observerMarginMs?: number
    claimRetryDelayMs?: number
    maxNotAttemptedRetries?: number
    maxConcurrentStatements?: number
    maxConcurrentSettles?: number
    settleTimeoutMs?: number
}

type SettledState = 'sent' | 'not_sent' | 'failed' | 'unknown'

type ResultLabel =
    | SettledState
    | 'settle_failed'
    | 'settle_missed'
    | 'already_sent'
    | 'already_failed'
    | 'already_unknown'
    | 'observer_unknown'
    | 'in_flight'
    | 'claim_failed'
    | 'job_lost'
    | 'retries_exhausted'

type DeliveryRow = {
    state: 'attempt_started' | SettledState
    attempt_token: string
    provider_message_id: string | null
    failed_reason: string | null
    observable_at: string | Date
    observable: boolean
}

const RUN_KEYLESS_LIFETIME = "interval '8 days'"

const CLAIM_ROUNDS = 2

const settleTries = { shadow: 1, enforce: 2 } satisfies Record<Exclude<DeliveryMode, 'off'>, number>

type Claimable = { kind: 'claimable' }

const CLAIM_SQL = `
INSERT INTO cyclotron_email_deliveries AS d
       (message_id, team_id, job_id, attempt_token, state, attempts, attempt_started_at, deadline_at, expires_at)
SELECT $1, $2, $3, $4, 'attempt_started', 1, NOW(), $6,
       GREATEST(COALESCE((SELECT expires_at FROM cyclotron_idempotency_keys WHERE id = $3), NOW() + ${RUN_KEYLESS_LIFETIME}),
                $6::timestamptz + make_interval(secs => $8::float8 / 1000))
 WHERE EXISTS (SELECT 1 FROM cyclotron_jobs
                WHERE id = $3 AND lock_id = $5 AND status = 'running' AND cancel_requested_at IS NULL)
ON CONFLICT (message_id) DO UPDATE
   SET state = 'attempt_started', attempt_token = EXCLUDED.attempt_token, unknown_by = NULL, failed_reason = NULL,
       job_id = EXCLUDED.job_id, attempt_started_at = NOW(), deadline_at = EXCLUDED.deadline_at, settled_at = NULL,
       attempts = CASE WHEN d.expires_at <= NOW() THEN 1 ELSE LEAST(d.attempts + 1, 32767) END,
       provider_message_id = CASE WHEN d.expires_at <= NOW() THEN NULL ELSE d.provider_message_id END,
       expires_at = GREATEST(d.expires_at, EXCLUDED.expires_at)
 WHERE d.state = 'not_sent'
    OR d.expires_at <= NOW()
    OR (d.state = 'attempt_started' AND d.attempt_token = ANY($7::uuid[]))
RETURNING message_id`

const SETTLE_SQL = `
UPDATE cyclotron_email_deliveries
   SET state = $3, settled_at = CASE WHEN state = $3 THEN settled_at ELSE NOW() END,
       unknown_by = CASE WHEN state = $3 THEN unknown_by END,
       failed_reason = CASE WHEN state = $3 THEN failed_reason ELSE $5 END,
       provider_message_id = COALESCE($4, provider_message_id)
 WHERE message_id = $1 AND attempt_token = $2
   AND (state = 'attempt_started' OR state = $3
        OR (state = 'unknown' AND unknown_by = 'observer' AND $3 IN ('sent', 'failed')))`

const READ_SQL = `
SELECT state, attempt_token, provider_message_id, failed_reason,
       deadline_at + make_interval(secs => $2::float8 / 1000) AS observable_at,
       deadline_at + make_interval(secs => $2::float8 / 1000) <= NOW() AS observable
  FROM cyclotron_email_deliveries
 WHERE message_id = $1 AND expires_at > NOW()`

const OBSERVER_UNKNOWN_SQL = `
UPDATE cyclotron_email_deliveries
   SET state = 'unknown', unknown_by = 'observer', settled_at = NOW()
 WHERE message_id = $1 AND attempt_token = $2 AND state = 'attempt_started'
   AND deadline_at + make_interval(secs => $3::float8 / 1000) <= NOW()`

const emailDeliveriesTotal = new Counter({
    name: 'cdp_email_deliveries_total',
    help: 'Email sends through the delivery record, by mode (shadow or enforce), result (the settled state, or why it was not attempted) and would (send, or stop: enforcement would not have sent it, which shadow mode only counts).',
    labelNames: ['mode', 'result', 'would'] as const,
})

const SETTLED_STATE = {
    accepted: 'sent',
    not_sent: 'not_sent',
    refused: 'failed',
    unknown: 'unknown',
} satisfies Record<SesSendOutcome['kind'], SettledState>

class NoConnectionBeforeDeadline extends Error {}

export class MessageDelivery {
    private readonly pool: Pool
    private readonly modeOf: (teamId: number) => DeliveryMode
    private readonly observerMarginMs: number
    private readonly claimRetryDelayMs: number
    private readonly maxNotAttemptedRetries: number
    private readonly settleTimeoutMs: number
    private readonly statementSlots: PoolSlots
    private readonly settleSlots: PoolSlots
    private readonly shadowSettles = new Set<Promise<unknown>>()

    constructor(options: MessageDeliveryOptions) {
        this.pool = options.pool
        this.modeOf = options.modeOf
        this.observerMarginMs = options.observerMarginMs ?? 5_000
        this.claimRetryDelayMs = options.claimRetryDelayMs ?? 5_000
        this.maxNotAttemptedRetries = options.maxNotAttemptedRetries ?? 5
        this.settleTimeoutMs = options.settleTimeoutMs ?? 5_000
        this.statementSlots = new PoolSlots(options.maxConcurrentStatements ?? 4)
        this.settleSlots = new PoolSlots(options.maxConcurrentSettles ?? 2)
    }

    async deliverOnce(attempt: MessageDeliveryAttempt, call: ProviderCall): Promise<DeliveryResult> {
        const mode = this.modeOf(attempt.teamId)
        if (mode === 'off') {
            return { kind: 'attempted', outcome: await call() }
        }
        const token = uuidv4()
        const deadline = Date.now() + attempt.claimTimeoutMs
        let wouldStop: DeliveryResult = { kind: 'not_attempted', reason: 'job_lost' }
        let claimMayHaveCommitted = false
        for (let round = 0; round < CLAIM_ROUNDS; round++) {
            const claimed = await this.claim(attempt, token, deadline)
            if (claimed === true) {
                return await this.attempt(mode, attempt, token, call)
            }
            const read = claimed === 'claim_failed' ? claimed : await this.readAfterLostClaim(attempt, deadline)
            if (read === 'claim_failed') {
                claimMayHaveCommitted = claimed === 'claim_failed'
                wouldStop = this.claimFailed(attempt, token)
                break
            }
            if (read.kind !== 'claimable') {
                wouldStop = read
                break
            }
        }
        this.count(mode, labelOf(wouldStop), 'stop')
        if (mode === 'enforce') {
            return wouldStop
        }
        logger.info('Shadow email delivery would not have sent this email', {
            messageId: attempt.messageId,
            teamId: attempt.teamId,
            result: labelOf(wouldStop),
        })
        let outcome: SesSendOutcome
        try {
            outcome = await call()
        } catch (error) {
            if (claimMayHaveCommitted) {
                this.settleInShadow(attempt.messageId, token, { kind: 'unknown', message: String(error) })
            }
            throw error
        }
        if (claimMayHaveCommitted) {
            this.settleInShadow(attempt.messageId, token, outcome)
        }
        return { kind: 'attempted', outcome }
    }

    async drain(): Promise<void> {
        await Promise.allSettled([...this.shadowSettles])
    }

    private settleInShadow(
        messageId: string,
        token: string,
        outcome: SesSendOutcome,
        counted?: (settled: 'settled' | 'missed' | 'failed') => void
    ): void {
        const settling = this.settle(messageId, token, outcome, settleTries.shadow).then(counted)
        this.shadowSettles.add(settling)
        void settling.finally(() => this.shadowSettles.delete(settling))
    }

    private async attempt(
        mode: Exclude<DeliveryMode, 'off'>,
        attempt: MessageDeliveryAttempt,
        token: string,
        call: ProviderCall
    ): Promise<DeliveryResult> {
        let outcome: SesSendOutcome
        try {
            outcome = await call()
        } catch (error) {
            const unknown: SesSendOutcome = { kind: 'unknown', message: String(error) }
            if (mode === 'shadow') {
                this.settleInShadow(attempt.messageId, token, unknown)
            } else {
                await this.settle(attempt.messageId, token, unknown, settleTries.enforce)
            }
            throw error
        }
        const countSettle = (settled: 'settled' | 'missed' | 'failed'): void =>
            this.count(mode, settled === 'settled' ? SETTLED_STATE[outcome.kind] : `settle_${settled}`, 'send')
        if (mode === 'shadow') {
            this.settleInShadow(attempt.messageId, token, outcome, countSettle)
            return { kind: 'attempted', outcome }
        }
        const settled = await this.settle(attempt.messageId, token, outcome, settleTries.enforce)
        countSettle(settled)
        if (settled === 'failed' && outcome.kind === 'not_sent') {
            return {
                kind: 'attempted',
                outcome,
                carry: { unsentTokens: [...(attempt.carry?.unsentTokens ?? []), token] },
            }
        }
        return { kind: 'attempted', outcome }
    }

    private async claim(
        attempt: MessageDeliveryAttempt,
        token: string,
        deadline: number
    ): Promise<boolean | 'claim_failed'> {
        try {
            const result = await this.queryBefore(this.statementSlots, deadline, CLAIM_SQL, [
                attempt.messageId,
                attempt.teamId,
                attempt.jobId,
                token,
                attempt.lockId,
                attempt.callDeadlineAt,
                attempt.carry?.unsentTokens ?? [],
                this.observerMarginMs,
            ])
            return result.rowCount === 1
        } catch (error) {
            logger.warn('Could not claim an email delivery', {
                messageId: attempt.messageId,
                teamId: attempt.teamId,
                error: String(error),
            })
            return 'claim_failed'
        }
    }

    private claimFailed(attempt: MessageDeliveryAttempt, token: string): DeliveryResult {
        return this.retryLater(
            { ...attempt, carry: { ...attempt.carry, unsentTokens: [...(attempt.carry?.unsentTokens ?? []), token] } },
            'claim_failed',
            new Date(Date.now() + this.claimRetryDelayMs)
        )
    }

    private retryLater(
        attempt: MessageDeliveryAttempt,
        reason: 'claim_failed' | 'in_flight',
        retryAt: Date
    ): DeliveryResult {
        const retries = (attempt.carry?.notAttemptedRetries ?? 0) + 1
        if (retries > this.maxNotAttemptedRetries) {
            return { kind: 'not_attempted', reason: 'retries_exhausted' }
        }
        return { kind: 'not_attempted', reason, retryAt, carry: { ...attempt.carry, notAttemptedRetries: retries } }
    }

    private async readAfterLostClaim(
        attempt: MessageDeliveryAttempt,
        deadline: number
    ): Promise<DeliveryResult | Claimable | 'claim_failed'> {
        try {
            return await this.readSettled(attempt, deadline)
        } catch (error) {
            logger.warn('Could not read an email delivery', {
                messageId: attempt.messageId,
                teamId: attempt.teamId,
                error: String(error),
            })
            return 'claim_failed'
        }
    }

    private async readSettled(attempt: MessageDeliveryAttempt, deadline: number): Promise<DeliveryResult | Claimable> {
        const result = await this.queryBefore<DeliveryRow>(this.statementSlots, deadline, READ_SQL, [
            attempt.messageId,
            this.observerMarginMs,
        ])
        const row = result.rows[0]
        switch (row?.state) {
            case 'sent':
                return { kind: 'already_sent', providerMessageId: row.provider_message_id }
            case 'failed':
                return { kind: 'already_settled', state: 'failed', reason: row.failed_reason }
            case 'unknown':
                return { kind: 'already_settled', state: 'unknown' }
            case 'attempt_started':
                if (!attempt.carry?.unsentTokens?.includes(row.attempt_token)) {
                    return await this.observeOtherAttempt(attempt, row, deadline)
                }
                return { kind: 'not_attempted', reason: 'job_lost' }
            case 'not_sent':
            case undefined:
                return { kind: 'claimable' }
        }
    }

    private async observeOtherAttempt(
        attempt: MessageDeliveryAttempt,
        row: DeliveryRow,
        deadline: number
    ): Promise<DeliveryResult | Claimable> {
        if (!row.observable) {
            return this.retryLater(attempt, 'in_flight', new Date(row.observable_at))
        }
        const written = await this.queryBefore(this.statementSlots, deadline, OBSERVER_UNKNOWN_SQL, [
            attempt.messageId,
            row.attempt_token,
            this.observerMarginMs,
        ])
        if (written.rowCount === 1) {
            return { kind: 'already_settled', state: 'unknown', byObserver: true }
        }
        return await this.readSettled(attempt, deadline)
    }

    private async settle(
        messageId: string,
        token: string,
        outcome: SesSendOutcome,
        tries: number
    ): Promise<'settled' | 'missed' | 'failed'> {
        const values = [
            messageId,
            token,
            SETTLED_STATE[outcome.kind],
            outcome.kind === 'accepted' ? outcome.messageId : null,
            outcome.kind === 'refused' ? outcome.errorName : null,
        ]
        for (let tried = 0; tried < tries; tried++) {
            try {
                const result = await this.queryBefore(
                    this.settleSlots,
                    Date.now() + this.settleTimeoutMs,
                    SETTLE_SQL,
                    values
                )
                return result.rowCount === 1 ? 'settled' : 'missed'
            } catch (error) {
                logger.warn('Could not settle an email delivery', { messageId, error: String(error) })
            }
        }
        return 'failed'
    }

    private async queryBefore<R extends QueryResultRow = QueryResultRow>(
        slots: PoolSlots,
        deadline: number,
        text: string,
        values: unknown[]
    ): Promise<QueryResult<R>> {
        if (Date.now() >= deadline) {
            throw new NoConnectionBeforeDeadline('The deadline passed before the statement')
        }
        const releaseSlot = await slots.acquire(deadline - Date.now())
        if (!releaseSlot) {
            throw new NoConnectionBeforeDeadline('No delivery slot before the deadline')
        }
        const client = await this.connectBefore(deadline, releaseSlot)
        if (Date.now() >= deadline) {
            client.release()
            releaseSlot()
            throw new NoConnectionBeforeDeadline('The deadline passed before the statement')
        }
        let broken: Error | undefined
        try {
            const query = { text, values, query_timeout: Math.max(1, deadline - Date.now()) }
            return await client.query<R>(query)
        } catch (error) {
            broken = error instanceof Error ? error : new Error(String(error))
            throw error
        } finally {
            client.release(broken)
            releaseSlot()
        }
    }

    private async connectBefore(deadline: number, releaseSlot: () => void): Promise<PoolClient> {
        const connecting = this.pool.connect()
        let timer: NodeJS.Timeout | undefined
        const timedOut = new Promise<never>((_, reject) => {
            timer = setTimeout(
                () => reject(new NoConnectionBeforeDeadline('No connection before the deadline')),
                deadline - Date.now()
            )
        })
        try {
            return await Promise.race([connecting, timedOut])
        } catch (error) {
            void connecting.then(
                (client) => {
                    client.release()
                    releaseSlot()
                },
                () => releaseSlot()
            )
            throw error
        } finally {
            clearTimeout(timer)
        }
    }

    private count(mode: DeliveryMode, result: ResultLabel, would: 'send' | 'stop'): void {
        emailDeliveriesTotal.inc({ mode, result, would })
    }
}

function labelOf(result: DeliveryResult): ResultLabel {
    switch (result.kind) {
        case 'attempted':
            return SETTLED_STATE[result.outcome.kind]
        case 'already_sent':
            return 'already_sent'
        case 'already_settled':
            if (result.state === 'failed') {
                return 'already_failed'
            }
            return result.byObserver ? 'observer_unknown' : 'already_unknown'
        case 'not_attempted':
            return result.reason
    }
}
