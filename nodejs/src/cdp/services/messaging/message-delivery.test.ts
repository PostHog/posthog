import { randomUUID as uuidv4 } from 'crypto'
import { readFileSync } from 'fs'
import { join } from 'path'
import { Pool, PoolClient, QueryConfig, QueryResult } from 'pg'

import {
    DeliveryAttempt,
    DeliveryCarry,
    DeliveryResult,
    MessageDelivery,
    MessageDeliveryOptions,
} from './message-delivery'
import { SesSendOutcome } from './ses-transport'

const DB_URL = 'postgres://posthog:posthog@localhost:5432/test_cyclotron_node'
const SCHEMA = `message_delivery_test_${uuidv4().replace(/-/g, '')}`
const HOT_SCHEMA = `${SCHEMA}_hot`
const urlOf = (schema: string): string => `${DB_URL}?options=${encodeURIComponent(`-c search_path=${schema}`)}`
const SCHEMA_URL = urlOf(SCHEMA)
const EXPIRED = `NOW() - interval '1 second'`
const MIGRATION = join(
    __dirname,
    '../../../../../rust/cyclotron-node-migrations/20261204000001_add_email_deliveries.sql'
)
const TEAM_ID = 2
const NO_CARRY: DeliveryCarry = { uncalledTokens: [], unsentTokens: [] }

const ACCEPTED: SesSendOutcome = { kind: 'accepted', messageId: 'ses-message-1' }
const THROTTLED: SesSendOutcome = {
    kind: 'not_sent',
    reason: 'throttled',
    errorName: 'TooManyRequestsException',
    message: 'slow down',
}
const REFUSED: SesSendOutcome = { kind: 'refused', errorName: 'MessageRejected', message: 'a@example.com' }
const UNKNOWN: SesSendOutcome = { kind: 'unknown', message: 'SES did not answer' }

type Job = { id: string; lockId: string }

type Row = {
    state: string
    unknown_by: string | null
    failed_reason: string | null
    attempts: number
    attempt_token: string
    provider_message_id: string | null
    job_id: string | null
    expires_at: Date
}

type Fault = 'reply' | 'lose_reply'

type Tap = (config: QueryConfig, index: number) => Promise<Fault> | Fault

const neverSent = (): never => {
    throw new Error('Query read timeout')
}

describe('MessageDelivery', () => {
    let db: Pool
    let tappedPools: Pool[] = []

    const createSchema = async (schema: string): Promise<void> => {
        const admin = new Pool({ connectionString: urlOf(schema) })
        await admin.query(`CREATE SCHEMA ${schema}`)
        for (const table of ['cyclotron_jobs', 'cyclotron_idempotency_keys']) {
            await admin.query(`CREATE TABLE ${table} (LIKE public.${table} INCLUDING ALL)`)
        }
        await admin.query(readFileSync(MIGRATION, 'utf8'))
        await admin.end()
    }

    beforeAll(async () => {
        await createSchema(SCHEMA)
        await createSchema(HOT_SCHEMA)
        db = new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 1_000 })
    })

    afterEach(async () => {
        await Promise.all(tappedPools.map((pool) => pool.end()))
        tappedPools = []
    })

    afterAll(async () => {
        await db.query(`DROP SCHEMA ${SCHEMA} CASCADE`)
        await db.query(`DROP SCHEMA ${HOT_SCHEMA} CASCADE`)
        await db.end()
    })

    const delivery = (options: Partial<MessageDeliveryOptions> = {}): MessageDelivery =>
        new MessageDelivery({ pool: db, ...options })

    const runningJob = async (id = uuidv4()): Promise<Job> => {
        const lockId = uuidv4()
        await db.query(
            `INSERT INTO cyclotron_jobs (id, team_id, queue_name, status, priority, scheduled, created, last_transition, lock_id)
             VALUES ($1, $2, 'email', 'running', 0, NOW(), NOW(), NOW(), $3)`,
            [id, TEAM_ID, lockId]
        )
        return { id, lockId }
    }

    const resetByJanitor = async (job: Job): Promise<Job> => {
        const lockId = uuidv4()
        await db.query('UPDATE cyclotron_jobs SET lock_id = $2 WHERE id = $1', [job.id, lockId])
        return { id: job.id, lockId }
    }

    const finishJob = (job: Job): Promise<unknown> => db.query('DELETE FROM cyclotron_jobs WHERE id = $1', [job.id])

    const attemptOf = (messageId: string, job: Job | null, carry?: DeliveryCarry): DeliveryAttempt => ({
        messageId,
        teamId: TEAM_ID,
        job,
        carry,
    })

    const carryOf = (result: DeliveryResult): DeliveryCarry | undefined =>
        'carry' in result ? result.carry : undefined

    const provider = (...outcomes: SesSendOutcome[]) => {
        const calls: SesSendOutcome[] = []
        return {
            calls,
            call: (): Promise<SesSendOutcome> => {
                const outcome = outcomes[Math.min(calls.length, outcomes.length - 1)]
                calls.push(outcome)
                return Promise.resolve(outcome)
            },
        }
    }

    const clock = (...readings: number[]): (() => number) => {
        let read = 0
        return () => readings[Math.min(read++, readings.length - 1)]
    }

    const rowOf = async (messageId: string): Promise<Row | undefined> =>
        (
            await db.query<Row>(
                `SELECT state, unknown_by, failed_reason, attempts, attempt_token, provider_message_id, job_id, expires_at
                 FROM cyclotron_email_deliveries WHERE message_id = $1`,
                [messageId]
            )
        ).rows[0]

    const ageRow = (messageId: string, set: string): Promise<unknown> =>
        db.query(`UPDATE cyclotron_email_deliveries SET ${set} WHERE message_id = $1`, [messageId])

    const tappedPool = (tap: Tap, connectionTimeoutMillis = 1_000): Pool => {
        const pool = new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis })
        const query = pool.query.bind(pool) as (config: QueryConfig) => Promise<unknown>
        let index = 0
        Object.assign(pool, {
            query: async (config: QueryConfig): Promise<unknown> => {
                const fault = await tap(config, index++)
                const result = await query(config)
                if (fault === 'lose_reply') {
                    throw new Error('Connection terminated unexpectedly')
                }
                return result
            },
        })
        tappedPools.push(pool)
        return pool
    }

    const pidOf = async (client: PoolClient): Promise<number> =>
        (await client.query<{ pid: number }>('SELECT pg_backend_pid() AS pid')).rows[0].pid

    const someoneWaitsOn = async (pid: number): Promise<boolean> => {
        for (let tries = 0; tries < 2_000; tries++) {
            const { rows } = await db.query<{ met: boolean }>(
                'SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE $1::int = ANY(pg_blocking_pids(pid))) AS met',
                [pid]
            )
            if (rows[0].met) {
                return true
            }
        }
        return false
    }

    it('sends once, records the provider id, and answers a reset job from the row', async () => {
        const messageId = uuidv4()
        const job = await runningJob()
        const ses = provider(ACCEPTED)

        const first = await delivery().deliverOnce(attemptOf(messageId, job), ses.call)
        const again = await delivery().deliverOnce(attemptOf(messageId, await resetByJanitor(job)), ses.call)

        expect(first).toEqual({ kind: 'attempted', outcome: ACCEPTED })
        expect(again).toEqual({ kind: 'already_sent', providerMessageId: 'ses-message-1' })
        expect(ses.calls).toHaveLength(1)
        expect(await rowOf(messageId)).toMatchObject({ state: 'sent', attempts: 1, job_id: job.id })
    })

    it.each<[string, SesSendOutcome, Partial<Row>, DeliveryResult]>([
        [
            'a known refusal',
            REFUSED,
            { state: 'failed', failed_reason: 'MessageRejected' },
            { kind: 'already_settled', state: 'failed', reason: 'MessageRejected' },
        ],
        [
            'a refusal with an unbounded name',
            { kind: 'refused', errorName: 'Rejected a@example.com', message: 'a@example.com' },
            { state: 'failed', failed_reason: 'other' },
            { kind: 'already_settled', state: 'failed', reason: 'other' },
        ],
        [
            'an unknown answer',
            UNKNOWN,
            { state: 'unknown', failed_reason: null, unknown_by: null },
            { kind: 'already_settled', state: 'unknown' },
        ],
    ])('never sends again after %s', async (_, outcome, row, next) => {
        const messageId = uuidv4()
        const job = await runningJob()
        const ses = provider(outcome, ACCEPTED)

        await delivery().deliverOnce(attemptOf(messageId, job), ses.call)
        const again = await delivery().deliverOnce(attemptOf(messageId, await resetByJanitor(job)), ses.call)

        expect(await rowOf(messageId)).toMatchObject(row)
        expect(again).toEqual(next)
        expect(ses.calls).toEqual([outcome])
    })

    it('records unknown when the provider call throws', async () => {
        const messageId = uuidv4()
        const job = await runningJob()

        await expect(
            delivery().deliverOnce(attemptOf(messageId, job), () => Promise.reject(new Error('socket hang up')))
        ).rejects.toThrow('socket hang up')

        expect(await rowOf(messageId)).toMatchObject({ state: 'unknown' })
    })

    it('sends a proven not_sent again until the attempt cap stops it', async () => {
        const messageId = uuidv4()
        const job = await runningJob()
        const ses = provider(THROTTLED)
        const capped = delivery({ maxProviderAttempts: 2 })

        const results = []
        for (let round = 0; round < 3; round++) {
            results.push(await capped.deliverOnce(attemptOf(messageId, job), ses.call))
        }

        expect(results.map((result) => result.kind)).toEqual(['attempted', 'attempted', 'not_attempted'])
        expect(results[2]).toEqual({ kind: 'not_attempted', reason: 'attempt_cap' })
        expect(ses.calls).toHaveLength(2)
        expect(await rowOf(messageId)).toMatchObject({ state: 'not_sent', attempts: 2 })
    })

    it.each<[string, (job: Job) => Promise<unknown>]>([
        [
            'another worker holds the lock',
            (job) => db.query('UPDATE cyclotron_jobs SET lock_id = $2 WHERE id = $1', [job.id, uuidv4()]),
        ],
        [
            'the job is no longer running',
            (job) => db.query(`UPDATE cyclotron_jobs SET status = 'available' WHERE id = $1`, [job.id]),
        ],
        [
            'the run was cancelled',
            (job) => db.query('UPDATE cyclotron_jobs SET cancel_requested_at = NOW() WHERE id = $1', [job.id]),
        ],
        ['the job is gone', finishJob],
    ])('does not send when %s', async (_, loseJob) => {
        const messageId = uuidv4()
        const job = await runningJob()
        await loseJob(job)
        const ses = provider(ACCEPTED)

        const result = await delivery().deliverOnce(attemptOf(messageId, job), ses.call)

        expect(result).toEqual({ kind: 'not_attempted', reason: 'job_lost' })
        expect(ses.calls).toHaveLength(0)
        expect(await rowOf(messageId)).toBeUndefined()
    })

    it('sends without a job and keeps job_id empty', async () => {
        const messageId = uuidv4()
        const ses = provider(ACCEPTED)

        await delivery().deliverOnce(attemptOf(messageId, null), ses.call)
        const again = await delivery().deliverOnce(attemptOf(messageId, null), ses.call)

        expect(again.kind).toBe('already_sent')
        expect(ses.calls).toHaveLength(1)
        expect(await rowOf(messageId)).toMatchObject({ state: 'sent', job_id: null })
    })

    describe('when another attempt holds the message', () => {
        const startedElsewhere = async (): Promise<{
            messageId: string
            job: Job
            answer: (o: SesSendOutcome) => void
            owner: Promise<DeliveryResult>
        }> => {
            const messageId = uuidv4()
            const job = await runningJob()
            let answer: (outcome: SesSendOutcome) => void = () => undefined
            let started: () => void = () => undefined
            const calling = new Promise<void>((resolve) => (started = resolve))
            const owner = delivery().deliverOnce(attemptOf(messageId, job), () => {
                started()
                return new Promise<SesSendOutcome>((resolve) => (answer = resolve))
            })
            await calling
            return { messageId, job, answer: (outcome) => answer(outcome), owner }
        }

        it.each([
            ['its own margin', {}],
            ['a shorter margin', { observerMarginMs: 3_000, statementTimeoutMs: 1_500 }],
        ])("waits for the owner's observation cutoff when the observer runs with %s", async (_, observer) => {
            const { messageId, job, answer, owner } = await startedElsewhere()
            const ses = provider(ACCEPTED)

            const result = await delivery(observer).deliverOnce(
                attemptOf(messageId, await resetByJanitor(job)),
                ses.call
            )
            answer(ACCEPTED)
            await owner

            const { cutoff, window_ms } = (
                await db.query<{ cutoff: Date; window_ms: number }>(
                    `SELECT deadline_at AS cutoff,
                            EXTRACT(EPOCH FROM deadline_at - attempt_started_at)::float8 * 1000 AS window_ms
                       FROM cyclotron_email_deliveries WHERE message_id = $1`,
                    [messageId]
                )
            ).rows[0]
            expect(window_ms).toBe(15_000)
            expect(result).toEqual({ kind: 'not_attempted', reason: 'in_flight', retryAt: new Date(cutoff) })
            expect(ses.calls).toHaveLength(0)
        })

        it.each<[string, SesSendOutcome, Partial<Row>]>([
            ['a late accept', ACCEPTED, { state: 'sent', unknown_by: null, provider_message_id: 'ses-message-1' }],
            ['a late refusal', REFUSED, { state: 'failed', unknown_by: null, failed_reason: 'MessageRejected' }],
            ['a late not_sent', THROTTLED, { state: 'unknown', unknown_by: 'observer' }],
        ])('records unknown past the deadline and never sends, then settles %s', async (_, late, settled) => {
            const { messageId, job, answer, owner } = await startedElsewhere()
            await ageRow(messageId, `deadline_at = NOW() - interval '1 minute'`)
            const ses = provider(ACCEPTED)

            const result = await delivery().deliverOnce(attemptOf(messageId, await resetByJanitor(job)), ses.call)

            expect(result).toEqual({ kind: 'already_settled', state: 'unknown' })
            expect(ses.calls).toHaveLength(0)
            expect(await rowOf(messageId)).toMatchObject({ state: 'unknown', unknown_by: 'observer' })

            answer(late)
            await owner
            expect(await rowOf(messageId)).toMatchObject(settled)
        })
    })

    describe('on a connection fault', () => {
        it('reuses the attempt slot of a claim whose reply was lost, so a cap of one still sends once', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(THROTTLED)
            const pool = tappedPool((_, index) => (index === 0 ? 'lose_reply' : 'reply'))

            const lost = await delivery({ pool, maxProviderAttempts: 1 }).deliverOnce(
                attemptOf(messageId, job),
                ses.call
            )
            const claimed = await rowOf(messageId)
            const reset = await resetByJanitor(job)
            const next = await delivery({ maxProviderAttempts: 1 }).deliverOnce(
                attemptOf(messageId, reset, carryOf(lost)),
                ses.call
            )
            const capped = await delivery({ maxProviderAttempts: 1 }).deliverOnce(
                attemptOf(messageId, reset, carryOf(next)),
                ses.call
            )

            expect(lost).toEqual({
                kind: 'not_attempted',
                reason: 'claim_failed',
                carry: { uncalledTokens: [claimed?.attempt_token], unsentTokens: [] },
            })
            expect(claimed).toMatchObject({ state: 'attempt_started', attempts: 1 })
            expect(next).toEqual({ kind: 'attempted', outcome: THROTTLED, carry: NO_CARRY })
            expect(capped).toEqual({ kind: 'not_attempted', reason: 'attempt_cap' })
            expect(ses.calls).toHaveLength(1)
            expect(await rowOf(messageId)).toMatchObject({ state: 'not_sent', attempts: 1 })
        })

        it.each<[string, number, DeliveryResult, SesSendOutcome[]]>([
            ['stops at a cap of one', 1, { kind: 'not_attempted', reason: 'attempt_cap' }, [THROTTLED]],
            ['sends again under a cap of two', 2, { kind: 'attempted', outcome: ACCEPTED }, [THROTTLED, ACCEPTED]],
        ])('counts a not_sent it could not settle as an attempt, and %s', async (_, cap, expected, calls) => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(THROTTLED, ACCEPTED)
            const pool = tappedPool((_, index) => (index === 0 ? 'reply' : neverSent()))

            const first = await delivery({ pool, maxProviderAttempts: cap }).deliverOnce(
                attemptOf(messageId, job),
                ses.call
            )
            const unsettled = await rowOf(messageId)
            const next = await delivery({ maxProviderAttempts: cap }).deliverOnce(
                attemptOf(messageId, job, carryOf(first)),
                ses.call
            )

            expect(first).toEqual({
                kind: 'attempted',
                outcome: THROTTLED,
                carry: { uncalledTokens: [], unsentTokens: [unsettled?.attempt_token] },
            })
            expect(unsettled).toMatchObject({ state: 'attempt_started', attempts: 1 })
            expect(next).toEqual(expected)
            expect(ses.calls).toEqual(calls)
        })

        it('does not send when the database cannot be reached', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const unreachable = new Pool({
                connectionString: 'postgres://posthog:posthog@127.0.0.1:1/none',
                connectionTimeoutMillis: 1_000,
            })
            tappedPools.push(unreachable)

            const result = await delivery({ pool: unreachable }).deliverOnce(attemptOf(messageId, job), ses.call)

            expect(result).toMatchObject({ kind: 'not_attempted', reason: 'claim_failed' })
            expect(ses.calls).toHaveLength(0)
        })

        it('stops once uncalled and unsent tokens together reach the carry limit', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const pool = tappedPool(neverSent)
            const capped = delivery({ pool, maxUnsentTokens: 2 })

            let carry: DeliveryCarry | undefined = { uncalledTokens: [], unsentTokens: [uuidv4()] }
            const results: DeliveryResult[] = []
            for (let round = 0; round < 2; round++) {
                const result = await capped.deliverOnce(attemptOf(messageId, job, carry), ses.call)
                carry = carryOf(result) ?? carry
                results.push(result)
            }

            expect(results.map((result) => result.kind === 'not_attempted' && result.reason)).toEqual([
                'claim_failed',
                'retries_exhausted',
            ])
            expect(ses.calls).toHaveLength(0)
        })

        it.each([
            ['stays held past the deadline', 1_000],
            ['frees up too late for a pool checkout', 950],
        ])('refuses a statement slot that %s, and carries no token for it', async (_, waitedMs) => {
            const messageId = uuidv4()
            const job = await runningJob()
            const holdingJob = await runningJob()
            const ses = provider(ACCEPTED)
            let releaseFirst: () => void = () => undefined
            const firstHeld = new Promise<void>((resolve) => (releaseFirst = resolve))
            const pool = tappedPool(async (_, index): Promise<Fault> => {
                if (index === 0) {
                    await firstHeld
                }
                return 'reply'
            }, 100)
            const oneSlot = delivery({ pool, statementSlots: 1, statementTimeoutMs: 1_000, observerMarginMs: 2_000 })

            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
            const holding = oneSlot.deliverOnce(attemptOf(uuidv4(), holdingJob), provider(ACCEPTED).call)
            const starving = oneSlot.deliverOnce(attemptOf(messageId, job), ses.call)
            await jest.advanceTimersByTimeAsync(waitedMs)
            releaseFirst()
            const starved = await starving
            jest.useRealTimers()
            await holding

            expect(starved).toEqual({ kind: 'not_attempted', reason: 'claim_failed', carry: NO_CARRY })
            expect(ses.calls).toHaveLength(0)
        })
    })

    describe('when a claim packet reaches the database late', () => {
        const lateClaim = (lateAt: number): { pool: Pool; replay: () => Promise<number | null> } => {
            let late: QueryConfig | undefined
            const pool = tappedPool((config, index) => {
                if (index === lateAt) {
                    late = config
                    neverSent()
                }
                return 'reply'
            })
            return { pool, replay: async () => (await db.query(late!)).rowCount }
        }

        it('ignores a first claim that lands after a retry settled the message', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(THROTTLED)
            const { pool, replay } = lateClaim(0)

            const timedOut = await delivery({ pool }).deliverOnce(attemptOf(messageId, job), ses.call)
            await delivery().deliverOnce(attemptOf(messageId, job, carryOf(timedOut)), ses.call)
            const settled = await rowOf(messageId)

            expect(await replay()).toBe(0)
            expect(settled).toMatchObject({ state: 'not_sent', attempts: 1 })
            expect(await rowOf(messageId)).toEqual(settled)
        })

        it('ignores a takeover that lands after a retry moved the attempt token on', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(THROTTLED)
            await delivery().deliverOnce(attemptOf(messageId, job), ses.call)
            const { pool, replay } = lateClaim(2)

            const timedOut = await delivery({ pool }).deliverOnce(attemptOf(messageId, job), ses.call)
            await delivery().deliverOnce(attemptOf(messageId, job, carryOf(timedOut)), ses.call)
            const settled = await rowOf(messageId)

            expect(await replay()).toBe(0)
            expect(settled).toMatchObject({ state: 'not_sent', attempts: 2 })
            expect(await rowOf(messageId)).toEqual(settled)
            expect(ses.calls).toHaveLength(2)
        })
    })

    describe('attempt window', () => {
        it.each([
            ['a slow claim leaves the provider only the rest of the window', 9_999, true],
            ['a quick claim leaves the provider the whole window', 0, false],
        ])('%s', async (_, claimTookMs, abortedSoon) => {
            const job = await runningJob()
            let aborted: boolean | undefined

            await delivery({ nowMs: clock(0, claimTookMs) }).deliverOnce(attemptOf(uuidv4(), job), async (deadline) => {
                await new Promise((resolve) => setTimeout(resolve, 50))
                aborted = deadline.aborted
                return ACCEPTED
            })

            expect(aborted).toBe(abortedSoon)
        })

        it('releases a claim that used up the window without calling the provider, and returns its attempt', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)

            const stalled = await delivery({ nowMs: clock(0, 10_000), maxProviderAttempts: 1 }).deliverOnce(
                attemptOf(messageId, job),
                ses.call
            )
            const released = await rowOf(messageId)
            const next = await delivery({ maxProviderAttempts: 1 }).deliverOnce(
                attemptOf(messageId, job, carryOf(stalled)),
                ses.call
            )

            expect(stalled).toEqual({ kind: 'not_attempted', reason: 'claim_failed', carry: NO_CARRY })
            expect(released).toMatchObject({ state: 'not_sent', attempts: 0 })
            expect(next).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(ses.calls).toHaveLength(1)
            expect(await rowOf(messageId)).toMatchObject({ state: 'sent', attempts: 1 })
        })

        it('leaves an observer unknown in place when it releases a stalled claim', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const pool = tappedPool(async (_, index): Promise<Fault> => {
                if (index === 1) {
                    await ageRow(messageId, `state = 'unknown', unknown_by = 'observer'`)
                }
                return 'reply'
            })

            const stalled = await delivery({ pool, nowMs: clock(0, 10_000) }).deliverOnce(
                attemptOf(messageId, job),
                ses.call
            )
            const next = await delivery().deliverOnce(attemptOf(messageId, job, carryOf(stalled)), ses.call)

            expect(stalled).toEqual({ kind: 'not_attempted', reason: 'claim_failed', carry: NO_CARRY })
            expect(next).toEqual({ kind: 'already_settled', state: 'unknown' })
            expect(ses.calls).toHaveLength(0)
            expect(await rowOf(messageId)).toMatchObject({ state: 'unknown', unknown_by: 'observer', attempts: 1 })
        })

        it('carries the token of a stalled claim it could not release, so a cap of one still sends once', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const pool = tappedPool((_, index) => (index === 0 ? 'reply' : neverSent()))

            const stalled = await delivery({ pool, nowMs: clock(0, 10_000), maxProviderAttempts: 1 }).deliverOnce(
                attemptOf(messageId, job),
                ses.call
            )
            const held = await rowOf(messageId)
            const next = await delivery({ maxProviderAttempts: 1 }).deliverOnce(
                attemptOf(messageId, job, carryOf(stalled)),
                ses.call
            )

            expect(stalled).toEqual({
                kind: 'not_attempted',
                reason: 'claim_failed',
                carry: { uncalledTokens: [held?.attempt_token], unsentTokens: [] },
            })
            expect(held).toMatchObject({ state: 'attempt_started', attempts: 1 })
            expect(next).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(ses.calls).toHaveLength(1)
            expect(await rowOf(messageId)).toMatchObject({ state: 'sent', attempts: 1 })
        })
    })

    it('lets a cancellation commit while a claim waits on the delivery row, and the claim keeps its snapshot', async () => {
        const messageId = uuidv4()
        const job = await runningJob()
        await delivery().deliverOnce(attemptOf(messageId, job), provider(THROTTLED).call)
        const rowHolder = await db.connect()
        const canceller = await db.connect()
        let claiming: Promise<DeliveryResult> | undefined
        let cancelled: QueryResult | undefined
        try {
            const holderPid = await pidOf(rowHolder)
            await rowHolder.query('BEGIN')
            await rowHolder.query('SELECT 1 FROM cyclotron_email_deliveries WHERE message_id = $1 FOR UPDATE', [
                messageId,
            ])
            claiming = delivery().deliverOnce(attemptOf(messageId, job), provider(ACCEPTED).call)
            expect(await someoneWaitsOn(holderPid)).toBe(true)
            await canceller.query(`SET lock_timeout = '1s'`)
            cancelled = await canceller.query('UPDATE cyclotron_jobs SET cancel_requested_at = NOW() WHERE id = $1', [
                job.id,
            ])
        } finally {
            await rowHolder.query('ROLLBACK')
            rowHolder.release()
            canceller.release()
        }
        const claimed = await claiming

        expect(cancelled?.rowCount).toBe(1)
        expect(claimed).toEqual({ kind: 'attempted', outcome: ACCEPTED })
    })

    it('gives a statement only the time its pool checkout allowance leaves', async () => {
        const messageId = uuidv4()
        const job = await runningJob()
        await delivery().deliverOnce(attemptOf(messageId, job), provider(THROTTLED).call)
        const pool = new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 900 })
        tappedPools.push(pool)
        const tight = delivery({ pool, statementTimeoutMs: 1_000, observerMarginMs: 2_000 })
        const rowHolder = await db.connect()
        const ses = provider(ACCEPTED)
        let result: DeliveryResult | undefined
        try {
            const holderPid = await pidOf(rowHolder)
            await rowHolder.query('BEGIN')
            await rowHolder.query('SELECT 1 FROM cyclotron_email_deliveries WHERE message_id = $1 FOR UPDATE', [
                messageId,
            ])
            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
            const claiming = tight.deliverOnce(attemptOf(messageId, job), ses.call)
            expect(await someoneWaitsOn(holderPid)).toBe(true)
            await jest.advanceTimersByTimeAsync(200)
            jest.useRealTimers()
            result = await claiming
        } finally {
            jest.useRealTimers()
            await rowHolder.query('ROLLBACK')
            rowHolder.release()
        }

        expect(result).toMatchObject({ kind: 'not_attempted', reason: 'claim_failed' })
        expect(ses.calls).toHaveLength(0)
    })

    describe('reclaim', () => {
        const keyFor = (jobId: string): Promise<unknown> =>
            db.query(
                `INSERT INTO cyclotron_idempotency_keys (id, team_id, fingerprint, expires_at)
                 VALUES ($1, $2, 'fingerprint', NOW() + interval '7 days')`,
                [jobId, TEAM_ID]
            )

        it('sends a new job generation after its idempotency key was reclaimed', async () => {
            const messageId = uuidv4()
            await keyFor(messageId)
            const ses = provider(ACCEPTED)
            await delivery().deliverOnce(attemptOf(messageId, await runningJob(messageId)), ses.call)
            await finishJob({ id: messageId, lockId: '' })
            await db.query(
                `UPDATE cyclotron_idempotency_keys SET created_at = (
                     SELECT attempt_started_at + interval '1 second' FROM cyclotron_email_deliveries WHERE message_id = $1)
                 WHERE id = $1`,
                [messageId]
            )

            const result = await delivery().deliverOnce(attemptOf(messageId, await runningJob(messageId)), ses.call)

            expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(ses.calls).toHaveLength(2)
            expect(await rowOf(messageId)).toMatchObject({ state: 'sent', attempts: 1 })
        })

        it('keeps an expired row while its job exists', async () => {
            const messageId = uuidv4()
            await keyFor(messageId)
            const job = await runningJob(messageId)
            const ses = provider(ACCEPTED)
            await delivery().deliverOnce(attemptOf(messageId, job), ses.call)
            await ageRow(messageId, `expires_at = ${EXPIRED}`)

            const result = await delivery().deliverOnce(attemptOf(messageId, await resetByJanitor(job)), ses.call)

            expect(result.kind).toBe('already_sent')
            expect(ses.calls).toHaveLength(1)
        })

        it.each([
            ['takes over an expired row', `expires_at = ${EXPIRED}`, 2],
            ['keeps a live row', `expires_at = NOW() + interval '1 day'`, 1],
        ])('another job %s whose job is gone', async (_, expiry, calls) => {
            const messageId = uuidv4()
            const first = await runningJob()
            const ses = provider(ACCEPTED)
            await delivery().deliverOnce(attemptOf(messageId, first), ses.call)
            await finishJob(first)
            await ageRow(messageId, expiry)

            await delivery().deliverOnce(attemptOf(messageId, await runningJob()), ses.call)

            expect(ses.calls).toHaveLength(calls)
        })
    })

    it('leaves expires_at alone on a settle so the update is HOT', async () => {
        const messageId = uuidv4()
        const oneConnection = new Pool({ connectionString: urlOf(HOT_SCHEMA), max: 1, connectionTimeoutMillis: 1_000 })
        const expiresAt = async (): Promise<Date> =>
            (
                await oneConnection.query<{ expires_at: Date }>(
                    'SELECT expires_at FROM cyclotron_email_deliveries WHERE message_id = $1',
                    [messageId]
                )
            ).rows[0].expires_at
        const updates = async (): Promise<{ all: number; hot: number }> => {
            await oneConnection.query('SELECT pg_stat_force_next_flush()')
            const result = await oneConnection.query<{ all: string; hot: string }>(
                `SELECT n_tup_upd AS all, n_tup_hot_upd AS hot FROM pg_stat_user_tables
                 WHERE schemaname = $1 AND relname = 'cyclotron_email_deliveries'`,
                [HOT_SCHEMA]
            )
            return { all: Number(result.rows[0].all), hot: Number(result.rows[0].hot) }
        }
        const before = await updates()
        let claimedExpiry: Date | undefined

        await new MessageDelivery({ pool: oneConnection }).deliverOnce(attemptOf(messageId, null), async () => {
            claimedExpiry = await expiresAt()
            return ACCEPTED
        })

        const after = await updates()
        expect(await expiresAt()).toEqual(claimedExpiry)
        expect({ all: after.all - before.all, hot: after.hot - before.hot }).toEqual({ all: 1, hot: 1 })
        await oneConnection.end()
    })

    describe('sweep', () => {
        const insertRow = async (
            state: string,
            jobId: string | null,
            expiresAt: string,
            messageId = uuidv4()
        ): Promise<string> => {
            await db.query(
                `INSERT INTO cyclotron_email_deliveries
                 (message_id, team_id, job_id, attempt_token, state, attempts, attempt_started_at, deadline_at, expires_at)
                 VALUES ($1, $2, $3, $4, $5, 1, NOW(), NOW(), ${expiresAt})`,
                [messageId, TEAM_ID, jobId, uuidv4(), state]
            )
            return messageId
        }

        const remaining = async (named: Map<string, string>): Promise<Record<string, string>> => {
            const left = await db.query<{ message_id: string; state: string; failed_reason: string | null }>(
                'SELECT message_id, state, failed_reason FROM cyclotron_email_deliveries'
            )
            return Object.fromEntries(
                left.rows.map((row) => [
                    named.get(row.message_id),
                    row.failed_reason ? `${row.state}: ${row.failed_reason}` : row.state,
                ])
            )
        }

        beforeEach(async () => {
            await db.query('DELETE FROM cyclotron_email_deliveries')
        })

        it('purges expired terminal rows without a job and resolves orphaned attempts for the next sweep', async () => {
            const live = await runningJob()
            const rows: [string, string, string | null, string][] = [
                ['sent, job gone', 'sent', uuidv4(), EXPIRED],
                ['sent, no job', 'sent', null, EXPIRED],
                ['unknown, job gone', 'unknown', uuidv4(), EXPIRED],
                ['attempt_started, job gone', 'attempt_started', uuidv4(), EXPIRED],
                ['not_sent, no job', 'not_sent', null, EXPIRED],
                ['sent, job running', 'sent', live.id, EXPIRED],
                ['attempt_started, job running', 'attempt_started', live.id, EXPIRED],
                ['failed, not expired', 'failed', uuidv4(), `NOW() + interval '1 day'`],
            ]
            const named = new Map<string, string>()
            for (const [name, state, jobId, expiresAt] of rows) {
                named.set(await insertRow(state, jobId, expiresAt), name)
            }
            const kept = {
                'sent, job running': 'sent',
                'attempt_started, job running': 'attempt_started',
                'failed, not expired': 'failed',
            }

            const first = await delivery().sweepExpired(100)
            const afterFirst = await remaining(named)
            const second = await delivery().sweepExpired(100)

            expect(first).toEqual({ purged: 3, resolved: 2, next: null })
            expect(afterFirst).toEqual({
                ...kept,
                'attempt_started, job gone': 'unknown',
                'not_sent, no job': 'failed: abandoned',
            })
            expect(second).toEqual({ purged: 2, resolved: 0, next: null })
            expect(await remaining(named)).toEqual(kept)
        })

        it('pages past expired rows whose job still runs, ties included, without moving their expiry', async () => {
            const live = await runningJob()
            const named = new Map<string, string>([
                [await insertRow('sent', live.id, `'2020-01-01 00:00:01+00'`), 'first live'],
                [
                    await insertRow(
                        'sent',
                        live.id,
                        `'2020-01-01 00:00:02+00'`,
                        '00000000-0000-4000-8000-000000000001'
                    ),
                    'second live',
                ],
                [
                    await insertRow(
                        'sent',
                        uuidv4(),
                        `'2020-01-01 00:00:02+00'`,
                        '00000000-0000-4000-8000-000000000002'
                    ),
                    'orphan with the same expiry',
                ],
            ])
            const expiries = async (): Promise<string[]> =>
                (
                    await db.query<{ expires_at: string }>(
                        'SELECT expires_at::text FROM cyclotron_email_deliveries ORDER BY expires_at'
                    )
                ).rows.map((row) => row.expires_at)
            const before = await expiries()

            const first = await delivery().sweepExpired(2)
            const second = await delivery().sweepExpired(2, first.next)

            expect(first).toMatchObject({ purged: 0, resolved: 0 })
            expect(first.next).not.toBeNull()
            expect(second).toEqual({ purged: 1, resolved: 0, next: null })
            expect(await remaining(named)).toEqual({ 'first live': 'sent', 'second live': 'sent' })
            expect(await expiries()).toEqual(before.slice(0, 2))
        })
    })

    it.each<[string, () => Partial<MessageDeliveryOptions>]>([
        [
            'an attempt window that a janitor reset could overtake',
            () => ({ attemptTimeoutMs: 15_000, observerMarginMs: 5_000 }),
        ],
        ['a pool that can wait forever for a connection', () => ({ pool: new Pool({ connectionString: SCHEMA_URL }) })],
        ['an observer margin shorter than every settle try', () => ({ observerMarginMs: 3_000 })],
        [
            'a pool that waits longer for a connection than a statement may take',
            () => ({ pool: new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 5_000 }) }),
        ],
    ])('rejects %s', (_, options) => {
        expect(() => delivery(options())).toThrow()
    })
})
