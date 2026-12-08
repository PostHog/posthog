import { randomUUID } from 'crypto'
import { Pool, PoolConfig, QueryResult, QueryResultRow } from 'pg'
import { Counter } from 'prom-client'

import { logger } from '~/common/utils/logger'

import { deadlineAfter, deadlineRemainingMs } from '../../utils/deadline'
import { Semaphore } from '../../utils/sempahore'
import { SesDeliveryNotice } from './helpers/ses-delivery-notice'
import { SesSendOutcome, refusalLabelOf } from './ses-transport'

export type DeliveryCarry = { uncalledTokens: string[]; unsentTokens: string[] }

export type DeliveryAttempt = {
    messageId: string
    teamId: number
    job: { id: string; lockId: string } | null
    carry?: DeliveryCarry
    rerun?: boolean
}

export type ProviderCall = (deadline: AbortSignal, attemptToken: string) => Promise<SesSendOutcome>

export type DeliveryResult =
    | { kind: 'attempted'; outcome: SesSendOutcome; carry?: DeliveryCarry }
    | { kind: 'already_sent'; providerMessageId: string | null }
    | { kind: 'already_settled'; state: 'failed'; reason: string | null }
    | { kind: 'already_settled'; state: 'unknown' }
    | { kind: 'not_attempted'; reason: 'job_lost' | 'attempt_cap' | 'retries_exhausted' | 'team_mismatch' }
    | { kind: 'not_attempted'; reason: 'in_flight'; retryAt: Date }
    | { kind: 'not_attempted'; reason: 'claim_failed'; carry: DeliveryCarry }

export type MessageDeliveryOptions = {
    pool: Pool
    attemptTimeoutMs?: number
    observerMarginMs?: number
    statementTimeoutMs?: number
    maxProviderAttempts?: number
    maxCarriedTokens?: number
    statementSlots?: number
    settleSlots?: number
}

export type SweepCursor = { expiresAt: string; messageId: string }

export type SweepResult = { purged: number; resolved: number; next: SweepCursor | null }

type NoticeOutcome = 'reconciled' | 'duplicate' | 'conflict' | 'unexpected_state' | 'ignored' | 'skipped'

type DeliveryState = 'attempt_started' | 'sent' | 'not_sent' | 'failed' | 'unknown'

type NoticeRow = { state: DeliveryState; provider_message_id: string | null }

type ReadRow = {
    held: boolean
    team_id: number | null
    state: DeliveryState | null
    attempt_token: string | null
    attempts: number | null
    provider_message_id: string | null
    failed_reason: string | null
    owner_gone: boolean | null
    observable: boolean | null
    observable_at: string | Date | null
}

type Takeover = { expectedToken: string; from: 'owner_gone' | 'not_sent' | 'attempt_started' | 'failed'; step: 0 | 1 }

type ClaimAgain = { kind: 'claim_again'; takeover: Takeover | null }

type NextStep =
    | DeliveryResult
    | ClaimAgain
    | { kind: 'observe'; token: string }
    | { kind: 'seal_capped'; token: string }

class NoDeliverySlot extends Error {
    constructor() {
        super('No email delivery slot before the deadline')
    }
}

class DeadlinePassed extends Error {
    constructor() {
        super('The deadline passed before the statement started')
    }
}

export const MAX_ATTEMPT_WINDOW_MS = 15_000

const MIN_STATEMENT_TIMEOUT_MS = 100

const MAX_SWEEP_BATCH = 10_000

const whole = (name: string, value: number, max = 2_147_483_647): number => {
    if (!Number.isSafeInteger(value) || value < 1 || value > max) {
        throw new Error(`The email delivery option ${name} must be a whole number from 1 to ${max}`)
    }
    return value
}

const noCarry = (): DeliveryCarry => ({ uncalledTokens: [], unsentTokens: [] })
const CLAIM_ROUNDS = 3
const WRITE_TRIES = 2
const TERMINAL_STATES = "('sent', 'failed', 'unknown')"

const lockHeld = (job: string, lock: string, team: string): string =>
    `(${job}::uuid IS NULL OR EXISTS (SELECT 1 FROM cyclotron_jobs
        WHERE id = ${job}::uuid AND lock_id = ${lock}::uuid AND team_id = ${team}::int
          AND status = 'running' AND cancel_requested_at IS NULL))`

const startedAtFor = (job: string): string =>
    `GREATEST(NOW(), (SELECT created_at FROM cyclotron_idempotency_keys WHERE id = ${job}::uuid))`

const expiryFor = (job: string): string =>
    `GREATEST((SELECT expires_at FROM cyclotron_idempotency_keys WHERE id = ${job}::uuid), NOW() + interval '8 days')`

const OWNER_GONE = `(EXISTS (SELECT 1 FROM cyclotron_idempotency_keys k
        WHERE k.id = d.job_id AND k.created_at > d.attempt_started_at)
    OR (d.expires_at <= NOW() AND NOT EXISTS (SELECT 1 FROM cyclotron_jobs o WHERE o.id = d.job_id)))`

const INSERT_CLAIM_SQL = `
INSERT INTO cyclotron_email_deliveries
       (message_id, team_id, job_id, attempt_token, state, attempts, attempt_started_at, deadline_at, expires_at)
SELECT $1, $6, $2::uuid, $4, 'attempt_started', 1, ${startedAtFor('$2')},
       NOW() + make_interval(secs => $5::float8 / 1000), ${expiryFor('$2')}
 WHERE ${lockHeld('$2', '$3', '$6')}
ON CONFLICT (message_id) DO NOTHING`

const TAKEOVER_SQL = `
UPDATE cyclotron_email_deliveries AS d
   SET state = 'attempt_started', attempt_token = $4, job_id = $2::uuid,
       unknown_by = NULL, failed_reason = NULL, settled_at = NULL, provider_message_id = NULL,
       attempts = CASE WHEN $7 IN ('owner_gone', 'failed') THEN 1 ELSE d.attempts + $8::int END,
       attempt_started_at = ${startedAtFor('$2')}, deadline_at = NOW() + make_interval(secs => $5::float8 / 1000),
       expires_at = GREATEST(d.expires_at, ${expiryFor('$2')})
 WHERE d.message_id = $1 AND d.team_id = $10::int AND d.attempt_token = $6::uuid AND ${lockHeld('$2', '$3', '$10')}
   AND CASE WHEN $7 = 'owner_gone' THEN ${OWNER_GONE} ELSE d.state = $7 AND d.attempts + $8::int <= $9::int END`

const READ_SQL = `
SELECT ${lockHeld('$2', '$3', '$4')} AS held, d.team_id, d.state, d.attempt_token, d.attempts, d.provider_message_id,
       d.failed_reason, ${OWNER_GONE} AS owner_gone,
       d.deadline_at <= NOW() AS observable, d.deadline_at AS observable_at
  FROM (SELECT 1) AS one LEFT JOIN cyclotron_email_deliveries d ON d.message_id = $1`

const OBSERVER_UNKNOWN_SQL = `
UPDATE cyclotron_email_deliveries
   SET state = 'unknown', unknown_by = 'observer', settled_at = NOW()
 WHERE message_id = $1 AND attempt_token = $2 AND team_id = $3 AND state = 'attempt_started'
   AND deadline_at <= NOW()`

const CAPPED_SQL = `
UPDATE cyclotron_email_deliveries
   SET state = 'failed', failed_reason = 'attempt_cap', settled_at = NOW(), unknown_by = NULL
 WHERE message_id = $1 AND attempt_token = $2 AND team_id = $3 AND state IN ('attempt_started', 'not_sent')`

const RELEASE_UNCALLED_SQL = `
UPDATE cyclotron_email_deliveries
   SET state = 'not_sent', attempts = GREATEST(attempts - 1, 0), settled_at = NOW(), unknown_by = NULL
 WHERE message_id = $1 AND attempt_token = $2 AND team_id = $3 AND state = 'attempt_started'`

const SETTLE_SQL = `
UPDATE cyclotron_email_deliveries
   SET state = $3, settled_at = NOW(), unknown_by = NULL, failed_reason = $5,
       provider_message_id = COALESCE($4, provider_message_id)
 WHERE message_id = $1 AND attempt_token = $2 AND team_id = $6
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

const NOTICE_MATCH = `message_id = $1 AND team_id = $2 AND attempt_token = $3
   AND attempt_started_at <= $4::timestamptz + interval '60 seconds'`

const RECONCILE_SQL = `
UPDATE cyclotron_email_deliveries
   SET state = 'sent', unknown_by = NULL, settled_at = COALESCE(settled_at, NOW()),
       provider_message_id = $5
 WHERE ${NOTICE_MATCH}
   AND (state IN ('attempt_started', 'unknown') OR (state = 'sent' AND provider_message_id IS NULL))`

const NOTICE_ROW_SQL = `SELECT state, provider_message_id FROM cyclotron_email_deliveries WHERE ${NOTICE_MATCH}`

const ATTEMPT_ROW_SQL = `
SELECT state, provider_message_id FROM cyclotron_email_deliveries
 WHERE message_id = $1 AND attempt_token = $2 AND team_id = $3`

const deliveryNoticesCounter = new Counter({
    name: 'cdp_email_delivery_reconcile_total',
    help: 'SES notices of provider acceptance checked against email delivery rows, by outcome and SES event type',
    labelNames: ['outcome', 'event_type'],
})

const deliveryWriteFailuresCounter = new Counter({
    name: 'cdp_email_delivery_write_failures_total',
    help: 'Email delivery row writes that failed, by operation: claim when no attempt could be claimed, so the email was not sent this time, and settle when an attempt outcome could not be recorded after every try',
    labelNames: ['operation'],
})

const outcomeOfNoticeRow = (row: NoticeRow | undefined, providerMessageId: string): NoticeOutcome => {
    switch (row?.state) {
        case 'sent':
            return row.provider_message_id === providerMessageId ? 'duplicate' : 'conflict'
        case 'not_sent':
        case 'failed':
            return 'unexpected_state'
        default:
            return 'ignored'
    }
}

const SETTLED_STATE = {
    accepted: 'sent',
    not_sent: 'not_sent',
    refused: 'failed',
    unknown: 'unknown',
} satisfies Record<SesSendOutcome['kind'], DeliveryState>

// A refusal of a retry leaves open whether the earlier request sent the email, so the row must not read as unsent.
const settledStateOf = (outcome: SesSendOutcome): DeliveryState =>
    outcome.kind === 'refused' && outcome.afterASendThatMayHaveReachedSes ? 'unknown' : SETTLED_STATE[outcome.kind]

const INSERT_AGAIN: ClaimAgain = { kind: 'claim_again', takeover: null }

function nextStepAfterLostClaim(
    row: ReadRow,
    attempt: DeliveryAttempt,
    carry: DeliveryCarry,
    maxProviderAttempts: number
): NextStep {
    if (!row.held) {
        return { kind: 'not_attempted', reason: 'job_lost' }
    }
    if (row.team_id !== null && row.team_id !== attempt.teamId) {
        return { kind: 'not_attempted', reason: 'team_mismatch' }
    }
    const token = row.attempt_token
    if (row.state === null || token === null) {
        return INSERT_AGAIN
    }
    if (row.owner_gone) {
        return { kind: 'claim_again', takeover: { expectedToken: token, from: 'owner_gone', step: 1 } }
    }
    const takeover = (from: Takeover['from'], step: 0 | 1): NextStep =>
        (row.attempts ?? 0) + step > maxProviderAttempts
            ? { kind: 'seal_capped', token }
            : { kind: 'claim_again', takeover: { expectedToken: token, from, step } }
    switch (row.state) {
        case 'sent':
            return { kind: 'already_sent', providerMessageId: row.provider_message_id }
        case 'failed':
            return attempt.rerun
                ? takeover('failed', 0)
                : { kind: 'already_settled', state: 'failed', reason: row.failed_reason }
        case 'unknown':
            return { kind: 'already_settled', state: 'unknown' }
        case 'not_sent':
            return takeover('not_sent', 1)
        case 'attempt_started':
            if (carry.uncalledTokens.includes(token)) {
                return takeover('attempt_started', 0)
            }
            if (carry.unsentTokens.includes(token)) {
                return takeover('attempt_started', 1)
            }
            return row.observable
                ? { kind: 'observe', token }
                : { kind: 'not_attempted', reason: 'in_flight', retryAt: new Date(row.observable_at ?? Date.now()) }
    }
}

export class MessageDelivery {
    private readonly pool: Pool
    private readonly attemptTimeoutMs: number
    private readonly observerMarginMs: number
    private readonly statementTimeoutMs: number
    private readonly maxProviderAttempts: number
    private readonly maxCarriedTokens: number
    private readonly connectTimeoutMs: number
    private readonly statementSlots: Semaphore
    private readonly settleSlots: Semaphore

    constructor(options: MessageDeliveryOptions) {
        this.pool = options.pool
        this.attemptTimeoutMs = whole('attemptTimeoutMs', options.attemptTimeoutMs ?? 10_000)
        this.observerMarginMs = whole('observerMarginMs', options.observerMarginMs ?? 5_000)
        this.statementTimeoutMs = whole('statementTimeoutMs', options.statementTimeoutMs ?? 2_000)
        this.maxProviderAttempts = whole('maxProviderAttempts', options.maxProviderAttempts ?? 5, 32_767)
        this.maxCarriedTokens = whole('maxCarriedTokens', options.maxCarriedTokens ?? 5)
        const statementSlots = whole('statementSlots', options.statementSlots ?? 4)
        const settleSlots = whole('settleSlots', options.settleSlots ?? 2)
        this.statementSlots = new Semaphore(statementSlots)
        this.settleSlots = new Semaphore(settleSlots)
        if (this.attemptTimeoutMs + this.observerMarginMs > MAX_ATTEMPT_WINDOW_MS) {
            throw new Error(`An email delivery attempt and its observer margin must fit in ${MAX_ATTEMPT_WINDOW_MS} ms`)
        }
        const pool = (this.pool as Pool & { options: PoolConfig }).options
        this.connectTimeoutMs = pool.connectionTimeoutMillis ?? 0
        if (
            this.statementTimeoutMs < MIN_STATEMENT_TIMEOUT_MS ||
            !(this.connectTimeoutMs > 0) ||
            this.connectTimeoutMs * 2 > this.statementTimeoutMs
        ) {
            throw new Error(`A statement timeout needs ${MIN_STATEMENT_TIMEOUT_MS} ms and twice the connection timeout`)
        }
        if (statementSlots + settleSlots > (pool.max ?? 10)) {
            throw new Error('The email delivery slots must fit in the pool, so a settle always finds a connection')
        }
        if (this.observerMarginMs < WRITE_TRIES * this.statementTimeoutMs) {
            throw new Error('The observer margin must cover every settle try, so an observer never races a settle')
        }
    }

    async deliverOnce(attempt: DeliveryAttempt, call: ProviderCall): Promise<DeliveryResult> {
        const carry = attempt.carry ?? noCarry()
        if (carry.uncalledTokens.length + carry.unsentTokens.length >= this.maxCarriedTokens) {
            for (const unsent of carry.unsentTokens) {
                if (!(await this.write(attempt, SETTLE_SQL, this.settleValues(attempt, unsent, 'not_sent')))) {
                    return this.claimFailed(attempt, 'the carried not_sent could not be recorded', carry)
                }
            }
            return { kind: 'not_attempted', reason: 'retries_exhausted' }
        }
        const token = randomUUID()
        let takeover: Takeover | null = null
        for (let round = 0; round < CLAIM_ROUNDS; round++) {
            const window = deadlineAfter(this.attemptTimeoutMs)
            let claimed: boolean
            try {
                claimed = await this.claim(attempt, token, takeover)
            } catch (error) {
                const uncalledTokens =
                    error instanceof NoDeliverySlot ? carry.uncalledTokens : [...carry.uncalledTokens, token]
                return this.claimFailed(attempt, error, { ...carry, uncalledTokens })
            }
            if (claimed) {
                return await this.callWithin(attempt, token, window, call)
            }
            let next: DeliveryResult | ClaimAgain
            try {
                next = await this.afterLostClaim(attempt, carry)
            } catch (error) {
                return this.claimFailed(attempt, error, carry)
            }
            if (next.kind !== 'claim_again') {
                return next
            }
            takeover = next.takeover
        }
        return { kind: 'not_attempted', reason: 'claim_failed', carry }
    }

    async sweepExpired(batchSize: number, after: SweepCursor | null = null): Promise<SweepResult> {
        whole('batchSize', batchSize, MAX_SWEEP_BATCH)
        const { rows } = await this.statement<{
            purged: number
            resolved: number
            scanned: number
            expires_at: string | null
            message_id: string | null
        }>(this.statementSlots, SWEEP_SQL, [batchSize, after?.expiresAt ?? null, after?.messageId ?? null])
        const { purged, resolved, scanned, expires_at, message_id } = rows[0]
        const next =
            scanned < batchSize || !expires_at || !message_id ? null : { expiresAt: expires_at, messageId: message_id }
        return { purged, resolved, next }
    }

    async reconcileSesNotice(notice: SesDeliveryNotice, deadline?: AbortSignal): Promise<void> {
        let outcome: NoticeOutcome
        try {
            outcome = await this.reconcile(notice, deadline)
        } catch (error) {
            deliveryNoticesCounter.inc({ outcome: 'error', event_type: notice.eventType })
            throw error
        }
        deliveryNoticesCounter.inc({ outcome, event_type: notice.eventType })
    }

    private async reconcile(notice: SesDeliveryNotice, deadline?: AbortSignal): Promise<NoticeOutcome> {
        const match = [notice.messageId, notice.teamId, notice.attemptToken, notice.mailTimestamp.toISOString()]
        let rows: NoticeRow[]
        try {
            const updated = await this.statement(
                this.statementSlots,
                RECONCILE_SQL,
                [...match, notice.providerMessageId],
                deadline
            )
            if (updated.rowCount === 1) {
                return 'reconciled'
            }
            rows = (await this.statement<NoticeRow>(this.statementSlots, NOTICE_ROW_SQL, match, deadline)).rows
        } catch (error) {
            if (error instanceof DeadlinePassed) {
                return 'skipped'
            }
            throw error
        }
        const outcome = outcomeOfNoticeRow(rows[0], notice.providerMessageId)
        if (outcome === 'conflict' || outcome === 'unexpected_state') {
            logger.error('An SES notice contradicts the recorded email delivery', {
                deliveryKey: notice.messageId,
                teamId: notice.teamId,
                eventType: notice.eventType,
                state: rows[0].state,
                existingProviderMessageId: rows[0].provider_message_id,
                incomingProviderMessageId: notice.providerMessageId,
            })
        }
        return outcome
    }

    private claimFailed(attempt: DeliveryAttempt, error: unknown, carry: DeliveryCarry): DeliveryResult {
        deliveryWriteFailuresCounter.inc({ operation: 'claim' })
        logger.warn('Could not claim an email delivery', {
            deliveryKey: attempt.messageId,
            teamId: attempt.teamId,
            error: String(error),
        })
        return { kind: 'not_attempted', reason: 'claim_failed', carry }
    }

    private async claim(attempt: DeliveryAttempt, token: string, takeover: Takeover | null): Promise<boolean> {
        const job = [attempt.messageId, attempt.job?.id ?? null, attempt.job?.lockId ?? null]
        const claim = [...job, token, this.attemptTimeoutMs + this.observerMarginMs]
        const { text, values } = takeover
            ? {
                  text: TAKEOVER_SQL,
                  values: [
                      ...claim,
                      takeover.expectedToken,
                      takeover.from,
                      takeover.step,
                      this.maxProviderAttempts,
                      attempt.teamId,
                  ],
              }
            : { text: INSERT_CLAIM_SQL, values: [...claim, attempt.teamId] }
        const result = await this.statement(this.statementSlots, text, values)
        return result.rowCount === 1
    }

    private async afterLostClaim(attempt: DeliveryAttempt, carry: DeliveryCarry): Promise<DeliveryResult | ClaimAgain> {
        const next = await this.readNextStep(attempt, carry)
        if (next.kind !== 'observe' && next.kind !== 'seal_capped') {
            return next
        }
        const sealing = next.kind === 'seal_capped'
        const written = await this.statement(this.statementSlots, sealing ? CAPPED_SQL : OBSERVER_UNKNOWN_SQL, [
            attempt.messageId,
            next.token,
            attempt.teamId,
        ])
        if (written.rowCount === 1) {
            return sealing
                ? { kind: 'not_attempted', reason: 'attempt_cap' }
                : { kind: 'already_settled', state: 'unknown' }
        }
        const reread = await this.readNextStep(attempt, carry)
        return reread.kind === 'observe' || reread.kind === 'seal_capped' ? INSERT_AGAIN : reread
    }

    private async readNextStep(attempt: DeliveryAttempt, carry: DeliveryCarry): Promise<NextStep> {
        const { rows } = await this.statement<ReadRow>(this.statementSlots, READ_SQL, [
            attempt.messageId,
            attempt.job?.id ?? null,
            attempt.job?.lockId ?? null,
            attempt.teamId,
        ])
        return nextStepAfterLostClaim(rows[0], attempt, carry, this.maxProviderAttempts)
    }

    private async callWithin(
        attempt: DeliveryAttempt,
        token: string,
        window: AbortSignal,
        call: ProviderCall
    ): Promise<DeliveryResult> {
        if (!deadlineRemainingMs(window)) {
            const released = await this.write(attempt, RELEASE_UNCALLED_SQL, [attempt.messageId, token, attempt.teamId])
            const carry = released ? noCarry() : { uncalledTokens: [token], unsentTokens: [] }
            return this.claimFailed(attempt, 'the claim outlasted the attempt window', carry)
        }
        let outcome: SesSendOutcome
        try {
            outcome = await call(window, token)
        } catch (error) {
            await this.settle(attempt, token, { kind: 'unknown', message: String(error) })
            throw error
        }
        const settled = await this.settle(attempt, token, outcome)
        if (outcome.kind === 'unknown' && settled?.rowCount === 0) {
            return { kind: 'attempted', outcome: await this.reconciledOutcome(attempt, token, outcome) }
        }
        if (outcome.kind !== 'not_sent') {
            return { kind: 'attempted', outcome }
        }
        return {
            kind: 'attempted',
            outcome,
            carry: settled ? noCarry() : { uncalledTokens: [], unsentTokens: [token] },
        }
    }

    private async reconciledOutcome(
        attempt: DeliveryAttempt,
        token: string,
        unknown: SesSendOutcome
    ): Promise<SesSendOutcome> {
        try {
            const { rows } = await this.statement<NoticeRow>(this.settleSlots, ATTEMPT_ROW_SQL, [
                attempt.messageId,
                token,
                attempt.teamId,
            ])
            const row = rows[0]
            return row?.state === 'sent' && row.provider_message_id
                ? { kind: 'accepted', messageId: row.provider_message_id }
                : unknown
        } catch {
            return unknown
        }
    }

    private settleValues(
        attempt: DeliveryAttempt,
        token: string,
        state: DeliveryState,
        providerMessageId: string | null = null,
        failedReason: string | null = null
    ): unknown[] {
        return [attempt.messageId, token, state, providerMessageId, failedReason, attempt.teamId]
    }

    private settle(attempt: DeliveryAttempt, token: string, outcome: SesSendOutcome): Promise<QueryResult | null> {
        const state = settledStateOf(outcome)
        return this.write(
            attempt,
            SETTLE_SQL,
            this.settleValues(
                attempt,
                token,
                state,
                outcome.kind === 'accepted' ? outcome.messageId : null,
                state === 'failed' && outcome.kind === 'refused' ? refusalLabelOf(outcome.errorName) : null
            )
        )
    }

    private async write(attempt: DeliveryAttempt, text: string, values: unknown[]): Promise<QueryResult | null> {
        for (let tried = 0; tried < WRITE_TRIES; tried++) {
            try {
                return await this.statement(this.settleSlots, text, values)
            } catch (error) {
                logger.warn('Could not settle an email delivery', {
                    deliveryKey: attempt.messageId,
                    teamId: attempt.teamId,
                    error: String(error),
                })
            }
        }
        deliveryWriteFailuresCounter.inc({ operation: 'settle' })
        return null
    }

    private async statement<R extends QueryResultRow = QueryResultRow>(
        slots: Semaphore,
        text: string,
        values: unknown[],
        deadline?: AbortSignal
    ): Promise<QueryResult<R>> {
        const startBy = performance.now() + this.statementTimeoutMs
        const timeout = AbortSignal.timeout(this.statementTimeoutMs)
        let admitted = false
        try {
            return await slots.run(
                () => {
                    admitted = true
                    if (deadline?.aborted) {
                        throw new DeadlinePassed()
                    }
                    const queryTimeoutMs = Math.floor(startBy - performance.now() - this.connectTimeoutMs)
                    if (queryTimeoutMs <= 0) {
                        throw new NoDeliverySlot()
                    }
                    const query = { text, values, query_timeout: queryTimeoutMs }
                    return this.pool.query<R>(query)
                },
                deadline ? AbortSignal.any([timeout, deadline]) : timeout
            )
        } catch (error) {
            if (admitted) {
                throw error
            }
            throw deadline?.aborted ? new DeadlinePassed() : new NoDeliverySlot()
        }
    }
}
