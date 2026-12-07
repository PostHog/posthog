import { randomUUID } from 'crypto'
import { Pool, PoolConfig, QueryResult, QueryResultRow } from 'pg'

import { logger } from '~/common/utils/logger'

import { PoolSlots } from '../cyclotron-v2/pool-slots'
import { SesSendOutcome, refusalLabelOf } from './ses-transport'

export type DeliveryCarry = { unsentTokens: string[] }

export type DeliveryAttempt = {
    messageId: string
    teamId: number
    job: { id: string; lockId: string } | null
    carry?: DeliveryCarry
}

export type ProviderCall = (deadline: AbortSignal) => Promise<SesSendOutcome>

export type DeliveryResult =
    | { kind: 'attempted'; outcome: SesSendOutcome; carry?: DeliveryCarry }
    | { kind: 'already_sent'; providerMessageId: string | null }
    | { kind: 'already_settled'; state: 'failed'; reason: string | null }
    | { kind: 'already_settled'; state: 'unknown' }
    | { kind: 'not_attempted'; reason: 'job_lost' | 'attempt_cap' | 'retries_exhausted' }
    | { kind: 'not_attempted'; reason: 'in_flight'; retryAt: Date }
    | { kind: 'not_attempted'; reason: 'claim_failed'; carry: DeliveryCarry }

export type MessageDeliveryOptions = {
    pool: Pool
    attemptTimeoutMs?: number
    observerMarginMs?: number
    statementTimeoutMs?: number
    maxProviderAttempts?: number
    maxUnsentTokens?: number
    statementSlots?: number
    settleSlots?: number
}

export type SweepCursor = { expiresAt: string; messageId: string }

export type SweepResult = { purged: number; resolved: number; next: SweepCursor | null }

type DeliveryState = 'attempt_started' | 'sent' | 'not_sent' | 'failed' | 'unknown'

type ReadRow = {
    held: boolean
    state: DeliveryState | null
    attempt_token: string | null
    attempts: number | null
    provider_message_id: string | null
    failed_reason: string | null
    owner_gone: boolean | null
    observable: boolean | null
    observable_at: string | Date | null
}

type ClaimAgain = { kind: 'claim_again' }

class NoDeliverySlot extends Error {
    constructor() {
        super('No email delivery slot before the deadline')
    }
}

type NextStep = DeliveryResult | ClaimAgain | { kind: 'observe'; token: string }

export const MAX_ATTEMPT_WINDOW_MS = 15_000

const CLAIM_ROUNDS = 2
const SETTLE_TRIES = 2
const TERMINAL_STATES = "('sent', 'failed', 'unknown')"

const lockHeld = (job: string, lock: string): string =>
    `(${job}::uuid IS NULL OR EXISTS (SELECT 1 FROM cyclotron_jobs
        WHERE id = ${job}::uuid AND lock_id = ${lock}::uuid AND status = 'running' AND cancel_requested_at IS NULL))`

const OWNER_GONE = `(EXISTS (SELECT 1 FROM cyclotron_idempotency_keys k
        WHERE k.id = d.job_id AND k.created_at > d.attempt_started_at)
    OR (d.expires_at <= NOW() AND NOT EXISTS (SELECT 1 FROM cyclotron_jobs o WHERE o.id = d.job_id)))`

const IN_BUDGET = 'clock_timestamp() < statement_timestamp() + make_interval(secs => $9::float8 / 1000)'

const CLAIM_SQL = `
INSERT INTO cyclotron_email_deliveries AS d
       (message_id, team_id, job_id, attempt_token, state, attempts, attempt_started_at, deadline_at, expires_at)
SELECT $1, $2, $3::uuid, $4, 'attempt_started', 1, NOW(), NOW() + make_interval(secs => $6::float8 / 1000),
       GREATEST((SELECT expires_at FROM cyclotron_idempotency_keys WHERE id = $3::uuid), NOW() + interval '8 days')
 WHERE ${lockHeld('$3', '$5')} AND ${IN_BUDGET}
ON CONFLICT (message_id) DO UPDATE
   SET state = 'attempt_started', attempt_token = EXCLUDED.attempt_token, job_id = EXCLUDED.job_id,
       unknown_by = NULL, failed_reason = NULL, settled_at = NULL, provider_message_id = NULL,
       attempts = CASE WHEN ${OWNER_GONE} THEN 1 ELSE d.attempts + 1 END,
       attempt_started_at = EXCLUDED.attempt_started_at, deadline_at = EXCLUDED.deadline_at,
       expires_at = GREATEST(d.expires_at, EXCLUDED.expires_at)
 WHERE (${OWNER_GONE}
        OR (d.attempts < $8
            AND (d.state = 'not_sent' OR (d.state = 'attempt_started' AND d.attempt_token = ANY($7::uuid[])))))
   AND ${IN_BUDGET}
RETURNING message_id`

const READ_SQL = `
SELECT ${lockHeld('$2', '$3')} AS held, d.state, d.attempt_token, d.attempts, d.provider_message_id,
       d.failed_reason, ${OWNER_GONE} AS owner_gone,
       d.deadline_at <= NOW() AS observable, d.deadline_at AS observable_at
  FROM (SELECT 1) AS one LEFT JOIN cyclotron_email_deliveries d ON d.message_id = $1`

const OBSERVER_UNKNOWN_SQL = `
UPDATE cyclotron_email_deliveries
   SET state = 'unknown', unknown_by = 'observer', settled_at = NOW()
 WHERE message_id = $1 AND attempt_token = $2 AND state = 'attempt_started'
   AND deadline_at <= NOW()`

const SETTLE_SQL = `
UPDATE cyclotron_email_deliveries
   SET state = $3, settled_at = NOW(), unknown_by = NULL, failed_reason = $5,
       provider_message_id = COALESCE($4, provider_message_id)
 WHERE message_id = $1 AND attempt_token = $2
   AND (state = 'attempt_started' OR (state = 'unknown' AND unknown_by = 'observer' AND $3 IN ('sent', 'failed')))`

const SWEEP_SQL = `
WITH batch AS (
    SELECT d.message_id, d.expires_at, d.state,
           NOT EXISTS (SELECT 1 FROM cyclotron_jobs j WHERE j.id = d.job_id) AS orphan
      FROM cyclotron_email_deliveries d
     WHERE d.expires_at <= NOW()
       AND (d.expires_at, d.message_id) > (COALESCE($2::timestamptz, '-infinity'), COALESCE($3::uuid, '00000000-0000-0000-0000-000000000000'))
     ORDER BY d.expires_at, d.message_id
     LIMIT $1
       FOR UPDATE OF d SKIP LOCKED
), purged AS (
    DELETE FROM cyclotron_email_deliveries d USING batch b
     WHERE d.message_id = b.message_id AND b.orphan AND b.state IN ${TERMINAL_STATES}
    RETURNING 1
), resolved AS (
    UPDATE cyclotron_email_deliveries d
       SET state = CASE WHEN b.state = 'attempt_started' THEN 'unknown' ELSE 'failed' END,
           unknown_by = CASE WHEN b.state = 'attempt_started' THEN 'observer' END,
           failed_reason = CASE WHEN b.state = 'not_sent' THEN 'abandoned' END,
           settled_at = NOW()
      FROM batch b
     WHERE d.message_id = b.message_id AND b.orphan AND b.state IN ('attempt_started', 'not_sent')
    RETURNING 1
)
SELECT (SELECT count(*) FROM purged)::int AS purged, (SELECT count(*) FROM resolved)::int AS resolved,
       (SELECT count(*) FROM batch)::int AS scanned, last.expires_at, last.message_id
  FROM (SELECT 1) AS one
  LEFT JOIN (SELECT expires_at::text, message_id FROM batch ORDER BY batch.expires_at DESC, message_id DESC LIMIT 1) AS last
    ON TRUE`

const SETTLED_STATE = {
    accepted: 'sent',
    not_sent: 'not_sent',
    refused: 'failed',
    unknown: 'unknown',
} satisfies Record<SesSendOutcome['kind'], DeliveryState>

function nextStepAfterLostClaim(row: ReadRow, unsentTokens: string[], maxProviderAttempts: number): NextStep {
    if (!row.held) {
        return { kind: 'not_attempted', reason: 'job_lost' }
    }
    if (row.state === null || row.owner_gone) {
        return { kind: 'claim_again' }
    }
    const capped = (row.attempts ?? 0) >= maxProviderAttempts
    switch (row.state) {
        case 'sent':
            return { kind: 'already_sent', providerMessageId: row.provider_message_id }
        case 'failed':
            return { kind: 'already_settled', state: 'failed', reason: row.failed_reason }
        case 'unknown':
            return { kind: 'already_settled', state: 'unknown' }
        case 'not_sent':
            return capped ? { kind: 'not_attempted', reason: 'attempt_cap' } : { kind: 'claim_again' }
        case 'attempt_started': {
            const token = row.attempt_token ?? ''
            if (unsentTokens.includes(token)) {
                return capped ? { kind: 'not_attempted', reason: 'attempt_cap' } : { kind: 'claim_again' }
            }
            return row.observable
                ? { kind: 'observe', token }
                : { kind: 'not_attempted', reason: 'in_flight', retryAt: new Date(row.observable_at ?? Date.now()) }
        }
    }
}

export class MessageDelivery {
    private readonly pool: Pool
    private readonly attemptTimeoutMs: number
    private readonly observerMarginMs: number
    private readonly statementTimeoutMs: number
    private readonly maxProviderAttempts: number
    private readonly maxUnsentTokens: number
    private readonly connectTimeoutMs: number
    private readonly statementSlots: PoolSlots
    private readonly settleSlots: PoolSlots

    constructor(options: MessageDeliveryOptions) {
        this.pool = options.pool
        this.attemptTimeoutMs = options.attemptTimeoutMs ?? 10_000
        this.observerMarginMs = options.observerMarginMs ?? 5_000
        this.statementTimeoutMs = options.statementTimeoutMs ?? 2_000
        this.maxProviderAttempts = options.maxProviderAttempts ?? 5
        this.maxUnsentTokens = options.maxUnsentTokens ?? 5
        this.statementSlots = new PoolSlots(options.statementSlots ?? 4)
        this.settleSlots = new PoolSlots(options.settleSlots ?? 2)
        if (this.attemptTimeoutMs + this.observerMarginMs > MAX_ATTEMPT_WINDOW_MS) {
            throw new Error(`An email delivery attempt and its observer margin must fit in ${MAX_ATTEMPT_WINDOW_MS} ms`)
        }
        this.connectTimeoutMs = (this.pool as Pool & { options: PoolConfig }).options.connectionTimeoutMillis ?? 0
        if (this.connectTimeoutMs <= 0 || this.connectTimeoutMs >= this.statementTimeoutMs) {
            throw new Error('The email delivery pool needs a connection timeout shorter than the statement timeout')
        }
        if (this.observerMarginMs < this.statementTimeoutMs) {
            throw new Error(
                'The observer margin must cover the claim statement, so a running provider call is never observed'
            )
        }
    }

    async deliverOnce(attempt: DeliveryAttempt, call: ProviderCall): Promise<DeliveryResult> {
        const unsentTokens = attempt.carry?.unsentTokens ?? []
        if (unsentTokens.length >= this.maxUnsentTokens) {
            return { kind: 'not_attempted', reason: 'retries_exhausted' }
        }
        const token = randomUUID()
        for (let round = 0; round < CLAIM_ROUNDS; round++) {
            let claimed: boolean
            try {
                claimed = await this.claim(attempt, token, unsentTokens)
            } catch (error) {
                const written = error instanceof NoDeliverySlot ? [] : [token]
                return this.claimFailed(attempt, error, [...unsentTokens, ...written])
            }
            if (claimed) {
                return await this.afterClaim(attempt, token, unsentTokens, call)
            }
            let next: DeliveryResult | ClaimAgain
            try {
                next = await this.afterLostClaim(attempt, unsentTokens)
            } catch (error) {
                return this.claimFailed(attempt, error, unsentTokens)
            }
            if (next.kind !== 'claim_again') {
                return next
            }
        }
        return { kind: 'not_attempted', reason: 'claim_failed', carry: { unsentTokens } }
    }

    async sweepExpired(batchSize: number, after: SweepCursor | null = null): Promise<SweepResult> {
        const { rows } = await this.pool.query<{
            purged: number
            resolved: number
            scanned: number
            expires_at: string | null
            message_id: string | null
        }>(SWEEP_SQL, [batchSize, after?.expiresAt ?? null, after?.messageId ?? null])
        const { purged, resolved, scanned, expires_at, message_id } = rows[0]
        const next =
            scanned < batchSize || !expires_at || !message_id ? null : { expiresAt: expires_at, messageId: message_id }
        return { purged, resolved, next }
    }

    private claimFailed(attempt: DeliveryAttempt, error: unknown, unsentTokens: string[]): DeliveryResult {
        logger.warn('Could not claim an email delivery', {
            messageId: attempt.messageId,
            teamId: attempt.teamId,
            error: String(error),
        })
        return { kind: 'not_attempted', reason: 'claim_failed', carry: { unsentTokens } }
    }

    private async claim(attempt: DeliveryAttempt, token: string, unsentTokens: string[]): Promise<boolean> {
        const result = await this.statement(this.statementSlots, CLAIM_SQL, (queryTimeoutMs) => [
            attempt.messageId,
            attempt.teamId,
            attempt.job?.id ?? null,
            token,
            attempt.job?.lockId ?? null,
            this.attemptTimeoutMs + this.observerMarginMs,
            unsentTokens,
            this.maxProviderAttempts,
            Math.floor(queryTimeoutMs / 2),
        ])
        return result.rowCount === 1
    }

    private async afterClaim(
        attempt: DeliveryAttempt,
        token: string,
        unsentTokens: string[],
        call: ProviderCall
    ): Promise<DeliveryResult> {
        let held: boolean
        try {
            held = (await this.read(attempt)).held
        } catch (error) {
            return this.claimFailed(attempt, error, [...unsentTokens, token])
        }
        if (!held) {
            await this.settle(attempt, token, { kind: 'not_sent', reason: 'never_reached_ses', message: 'job lost' })
            return { kind: 'not_attempted', reason: 'job_lost' }
        }
        return await this.callOnce(attempt, token, call)
    }

    private async afterLostClaim(
        attempt: DeliveryAttempt,
        unsentTokens: string[]
    ): Promise<DeliveryResult | ClaimAgain> {
        const next = await this.readNextStep(attempt, unsentTokens)
        if (next.kind !== 'observe') {
            return next
        }
        const written = await this.statement(this.statementSlots, OBSERVER_UNKNOWN_SQL, [attempt.messageId, next.token])
        if (written.rowCount === 1) {
            return { kind: 'already_settled', state: 'unknown' }
        }
        const reread = await this.readNextStep(attempt, unsentTokens)
        return reread.kind === 'observe' ? { kind: 'claim_again' } : reread
    }

    private async readNextStep(attempt: DeliveryAttempt, unsentTokens: string[]): Promise<NextStep> {
        return nextStepAfterLostClaim(await this.read(attempt), unsentTokens, this.maxProviderAttempts)
    }

    private async read(attempt: DeliveryAttempt): Promise<ReadRow> {
        const result = await this.statement<ReadRow>(this.statementSlots, READ_SQL, [
            attempt.messageId,
            attempt.job?.id ?? null,
            attempt.job?.lockId ?? null,
        ])
        return result.rows[0]
    }

    private async callOnce(attempt: DeliveryAttempt, token: string, call: ProviderCall): Promise<DeliveryResult> {
        let outcome: SesSendOutcome
        try {
            outcome = await call(AbortSignal.timeout(this.attemptTimeoutMs))
        } catch (error) {
            await this.settle(attempt, token, { kind: 'unknown', message: String(error) })
            throw error
        }
        const settled = await this.settle(attempt, token, outcome)
        if (outcome.kind !== 'not_sent') {
            return { kind: 'attempted', outcome }
        }
        return { kind: 'attempted', outcome, carry: { unsentTokens: settled ? [] : [token] } }
    }

    private async settle(attempt: DeliveryAttempt, token: string, outcome: SesSendOutcome): Promise<boolean> {
        const values = [
            attempt.messageId,
            token,
            SETTLED_STATE[outcome.kind],
            outcome.kind === 'accepted' ? outcome.messageId : null,
            outcome.kind === 'refused' ? refusalLabelOf(outcome.errorName) : null,
        ]
        for (let tried = 0; tried < SETTLE_TRIES; tried++) {
            try {
                await this.statement(this.settleSlots, SETTLE_SQL, values)
                return true
            } catch (error) {
                logger.warn('Could not settle an email delivery', {
                    messageId: attempt.messageId,
                    teamId: attempt.teamId,
                    error: String(error),
                })
            }
        }
        return false
    }

    private async statement<R extends QueryResultRow = QueryResultRow>(
        slots: PoolSlots,
        text: string,
        values: unknown[] | ((queryTimeoutMs: number) => unknown[])
    ): Promise<QueryResult<R>> {
        const deadline = Date.now() + this.statementTimeoutMs
        const releaseSlot = await slots.acquire(this.statementTimeoutMs)
        const queryTimeoutMs = deadline - Date.now() - this.connectTimeoutMs
        if (!releaseSlot || queryTimeoutMs <= 0) {
            releaseSlot?.()
            throw new NoDeliverySlot()
        }
        try {
            const params = typeof values === 'function' ? values(queryTimeoutMs) : values
            const query = { text, values: params, query_timeout: queryTimeoutMs }
            const result = await this.pool.query<R>(query)
            if (Date.now() >= deadline) {
                throw new Error('An email delivery statement answered after its deadline')
            }
            return result
        } finally {
            releaseSlot()
        }
    }
}
