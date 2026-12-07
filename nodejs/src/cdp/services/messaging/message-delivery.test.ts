import { randomUUID as uuidv4 } from 'crypto'
import { readFileSync } from 'fs'
import { join } from 'path'
import { Pool, PoolClient, QueryConfig } from 'pg'

import { DeliveryAttempt, DeliveryResult, MessageDelivery, MessageDeliveryOptions } from './message-delivery'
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

const ACCEPTED: SesSendOutcome = { kind: 'accepted', messageId: 'ses-message-1' }
const THROTTLED: SesSendOutcome = {
    kind: 'not_sent',
    reason: 'throttled',
    errorName: 'TooManyRequestsException',
    message: 'slow down',
}
const UNKNOWN: SesSendOutcome = { kind: 'unknown', message: 'SES did not answer' }

type Job = { id: string; lockId: string }

type Row = {
    state: string
    unknown_by: string | null
    failed_reason: string | null
    attempts: number
    provider_message_id: string | null
    job_id: string | null
    expires_at: Date
}

describe('MessageDelivery', () => {
    let db: Pool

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

    const attemptOf = (messageId: string, job: Job | null, unsentTokens?: string[]): DeliveryAttempt => ({
        messageId,
        teamId: TEAM_ID,
        job,
        carry: unsentTokens ? { unsentTokens } : undefined,
    })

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

    const rowOf = async (messageId: string): Promise<Row | undefined> =>
        (
            await db.query<Row>(
                `SELECT state, unknown_by, failed_reason, attempts, provider_message_id, job_id, expires_at
                 FROM cyclotron_email_deliveries WHERE message_id = $1`,
                [messageId]
            )
        ).rows[0]

    const ageRow = (messageId: string, set: string): Promise<unknown> =>
        db.query(`UPDATE cyclotron_email_deliveries SET ${set} WHERE message_id = $1`, [messageId])

    type Faults = {
        dropNextReply: boolean
        holdNext?: Promise<void>
        silenceCommit?: boolean
        stall?: { after: 'statement' | 'commit'; reached: () => void; resume: Promise<void> }
    }

    const faultyPool = (connectionTimeoutMillis = 1_000): { pool: Pool; faults: Faults; closeSilenced: () => void } => {
        const pool = new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis })
        const connect = pool.connect.bind(pool) as () => Promise<PoolClient>
        const faults: Faults = { dropNextReply: false }
        const wrapped = new WeakSet<PoolClient>()
        const silenced = new Map<PoolClient, () => void>()
        const stallAfter = async (step: 'begin' | 'statement' | 'commit'): Promise<void> => {
            const stall = faults.stall
            if (stall?.after === step) {
                faults.stall = undefined
                stall.reached()
                await stall.resume
            }
        }
        Object.assign(pool, {
            connect: async (): Promise<PoolClient> => {
                const held = faults.holdNext
                faults.holdNext = undefined
                await held
                const client = await connect()
                const release = client.release.bind(client)
                client.release = (error?: Error | boolean): void => {
                    if (!silenced.has(client)) {
                        release(error)
                    }
                }
                if (!wrapped.has(client)) {
                    wrapped.add(client)
                    const query = client.query.bind(client) as (config: QueryConfig) => Promise<unknown>
                    Object.assign(client, {
                        query: async (config: QueryConfig): Promise<unknown> => {
                            const commit = config.text === 'COMMIT'
                            if (commit && faults.silenceCommit) {
                                faults.silenceCommit = false
                                client.on('error', () => undefined)
                                silenced.set(client, () => release(true))
                                throw new Error('Query read timeout')
                            }
                            const result = await query(config)
                            if (commit && faults.dropNextReply) {
                                faults.dropNextReply = false
                                throw new Error('Connection terminated unexpectedly')
                            }
                            await stallAfter(commit ? 'commit' : config.values ? 'statement' : 'begin')
                            return result
                        },
                    })
                }
                return client
            },
        })
        const closeSilenced = (): void => {
            silenced.forEach((close) => close())
            silenced.clear()
        }
        return { pool, faults, closeSilenced }
    }

    const cancelCommits = async (job: Job): Promise<boolean> => {
        const canceller = await db.connect()
        try {
            await canceller.query('BEGIN')
            await canceller.query("SET LOCAL lock_timeout = '3s'")
            await canceller.query('UPDATE cyclotron_jobs SET cancel_requested_at = NOW() WHERE id = $1', [job.id])
            await canceller.query('COMMIT')
            return true
        } catch {
            await canceller.query('ROLLBACK')
            return false
        } finally {
            canceller.release()
        }
    }

    const pidOf = async (client: PoolClient): Promise<number> =>
        (await client.query<{ pid: number }>('SELECT pg_backend_pid() AS pid')).rows[0].pid

    const waitUntil = async (condition: string, pid: number): Promise<boolean> => {
        for (let tries = 0, giveUpAt = Date.now() + 5_000; tries < 2_000 && Date.now() < giveUpAt; tries++) {
            if ((await db.query<{ met: boolean }>(`SELECT ${condition} AS met`, [pid])).rows[0].met) {
                return true
            }
        }
        return false
    }

    const someoneWaitsOn = (pid: number): Promise<boolean> =>
        waitUntil('EXISTS (SELECT 1 FROM pg_stat_activity WHERE $1::int = ANY(pg_blocking_pids(pid)))', pid)

    const waitsOnALock = (pid: number): Promise<boolean> => waitUntil('cardinality(pg_blocking_pids($1::int)) > 0', pid)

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
            { kind: 'refused', errorName: 'MessageRejected', message: 'a@example.com is not verified' },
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

    it('sends a proven not_sent again until the attempt cap in the claim stops it', async () => {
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
            ['a shorter margin', { observerMarginMs: 2_000, statementTimeoutMs: 1_500 }],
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

        it('records unknown past the deadline and never sends, then accepts the owner late settle', async () => {
            const { messageId, job, answer, owner } = await startedElsewhere()
            await ageRow(messageId, `deadline_at = NOW() - interval '1 minute'`)
            const ses = provider(ACCEPTED)

            const result = await delivery().deliverOnce(attemptOf(messageId, await resetByJanitor(job)), ses.call)

            expect(result).toEqual({ kind: 'already_settled', state: 'unknown' })
            expect(ses.calls).toHaveLength(0)
            expect(await rowOf(messageId)).toMatchObject({ state: 'unknown', unknown_by: 'observer' })

            answer(ACCEPTED)
            await owner
            expect(await rowOf(messageId)).toMatchObject({
                state: 'sent',
                unknown_by: null,
                provider_message_id: 'ses-message-1',
            })
        })
    })

    describe('on a connection fault', () => {
        it('takes over its own claim after the claim reply was lost, and sends once', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const { pool, faults } = faultyPool()
            faults.dropNextReply = true

            const first = await delivery({ pool }).deliverOnce(attemptOf(messageId, job), ses.call)
            await pool.end()
            expect(first).toMatchObject({ kind: 'not_attempted', reason: 'claim_failed' })
            expect(await rowOf(messageId)).toMatchObject({ state: 'attempt_started' })

            const carry = first.kind === 'not_attempted' && first.reason === 'claim_failed' ? first.carry : undefined
            const next = await delivery().deliverOnce(
                { ...attemptOf(messageId, await resetByJanitor(job)), carry },
                ses.call
            )

            expect(next).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(ses.calls).toHaveLength(1)
            expect(await rowOf(messageId)).toMatchObject({ state: 'sent', attempts: 2 })
        })

        it('lets a cancellation commit when the connection goes silent after the claim ran', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const { pool, faults, closeSilenced } = faultyPool(500)
            faults.silenceCommit = true
            let result: DeliveryResult | undefined
            let cancelled = false
            try {
                result = await delivery({ pool, statementTimeoutMs: 1_000 }).deliverOnce(
                    attemptOf(messageId, job),
                    ses.call
                )
                cancelled = await cancelCommits(job)
            } finally {
                closeSilenced()
                await pool.end()
            }

            expect(result).toMatchObject({ kind: 'not_attempted', reason: 'claim_failed' })
            expect(cancelled).toBe(true)
            expect(ses.calls).toHaveLength(0)
        })

        it.each([
            ['the claim reply', 'statement' as const, undefined],
            ['the commit reply', 'commit' as const, 'attempt_started'],
        ])('does not send when the worker stalls past the deadline after %s', async (_, after, state) => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const { pool, faults } = faultyPool()
            let resume: () => void = () => undefined
            const reached = new Promise<void>((resolve) => {
                faults.stall = { after, reached: resolve, resume: new Promise<void>((go) => (resume = go)) }
            })

            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
            let result: DeliveryResult | undefined
            try {
                const claiming = delivery({ pool }).deliverOnce(attemptOf(messageId, job), ses.call)
                await reached
                await jest.advanceTimersByTimeAsync(2_001)
                resume()
                result = await claiming
            } finally {
                jest.useRealTimers()
                await pool.end()
            }

            expect(result).toMatchObject({ kind: 'not_attempted', reason: 'claim_failed' })
            expect((await rowOf(messageId))?.state).toBe(state)
            expect(ses.calls).toHaveLength(0)
        })

        it('does not send when the database cannot be reached', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const unreachable = new Pool({
                connectionString: 'postgres://posthog:posthog@127.0.0.1:1/none',
                connectionTimeoutMillis: 1_000,
            })

            const result = await delivery({ pool: unreachable }).deliverOnce(attemptOf(messageId, job), ses.call)
            await unreachable.end()

            expect(result).toMatchObject({ kind: 'not_attempted', reason: 'claim_failed' })
            expect(ses.calls).toHaveLength(0)
        })

        it('carries only the token of a not_sent it could not settle, so the next attempt takes it over', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(THROTTLED, ACCEPTED)
            const lostReply = faultyPool()
            lostReply.faults.dropNextReply = true
            const lost = await delivery({ pool: lostReply.pool }).deliverOnce(attemptOf(messageId, job), ses.call)
            await lostReply.pool.end()
            const lostCarry = lost.kind === 'not_attempted' && lost.reason === 'claim_failed' ? lost.carry : undefined
            const closing = new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 1_000 })

            const first = await delivery({ pool: closing }).deliverOnce(
                { ...attemptOf(messageId, job), carry: lostCarry },
                () => {
                    void closing.end()
                    return ses.call()
                }
            )
            expect(await rowOf(messageId)).toMatchObject({ state: 'attempt_started' })

            const carry = first.kind === 'attempted' ? first.carry : undefined
            expect(carry?.unsentTokens).toHaveLength(1)
            expect(carry?.unsentTokens).not.toEqual(lostCarry?.unsentTokens)
            const next = await delivery().deliverOnce({ ...attemptOf(messageId, job), carry }, ses.call)

            expect(next).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(ses.calls).toEqual([THROTTLED, ACCEPTED])
        })

        it('stops once failed claims have carried too many unsent tokens', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const pool = new Pool({
                connectionString: 'postgres://posthog:posthog@127.0.0.1:1/none',
                connectionTimeoutMillis: 1_000,
            })
            const capped = delivery({ pool, maxUnsentTokens: 2 })

            let carry: DeliveryAttempt['carry']
            const results: DeliveryResult[] = []
            for (let round = 0; round < 3; round++) {
                const result = await capped.deliverOnce({ ...attemptOf(messageId, job), carry }, ses.call)
                carry = result.kind === 'not_attempted' && result.reason === 'claim_failed' ? result.carry : carry
                results.push(result)
            }
            await pool.end()

            expect(results.map((result) => result.kind === 'not_attempted' && result.reason)).toEqual([
                'claim_failed',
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
            const { pool, faults } = faultyPool(100)
            let releaseFirst: () => void = () => undefined
            faults.holdNext = new Promise<void>((resolve) => (releaseFirst = resolve))
            const oneSlot = delivery({ pool, statementSlots: 1, statementTimeoutMs: 1_000 })

            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
            const holding = oneSlot.deliverOnce(attemptOf(uuidv4(), holdingJob), provider(ACCEPTED).call)
            const starving = oneSlot.deliverOnce(attemptOf(messageId, job), ses.call)
            await jest.advanceTimersByTimeAsync(waitedMs)
            releaseFirst()
            const starved = await starving
            jest.useRealTimers()
            await holding
            await pool.end()

            expect(starved).toEqual({ kind: 'not_attempted', reason: 'claim_failed', carry: { unsentTokens: [] } })
            expect(ses.calls).toHaveLength(0)
        })
    })

    it('makes a cancellation wait for a claim that read the running job', async () => {
        const messageId = uuidv4()
        const job = await runningJob()
        await delivery().deliverOnce(attemptOf(messageId, job), provider(THROTTLED).call)
        const rowHolder = await db.connect()
        const canceller = await db.connect()
        const ses = provider(ACCEPTED)
        let claimWaited = false
        let cancelWaited = false
        let result: DeliveryResult | undefined
        try {
            const [holderPid, cancellerPid] = [await pidOf(rowHolder), await pidOf(canceller)]
            await rowHolder.query('BEGIN')
            await rowHolder.query('SELECT 1 FROM cyclotron_email_deliveries WHERE message_id = $1 FOR UPDATE', [
                messageId,
            ])
            const claiming = delivery().deliverOnce(attemptOf(messageId, job), ses.call)
            claimWaited = await someoneWaitsOn(holderPid)
            const cancelling = canceller.query('UPDATE cyclotron_jobs SET cancel_requested_at = NOW() WHERE id = $1', [
                job.id,
            ])
            cancelWaited = await waitsOnALock(cancellerPid)
            await rowHolder.query('COMMIT')
            result = await claiming
            await cancelling
        } finally {
            await rowHolder.query('ROLLBACK')
            rowHolder.release()
            canceller.release()
        }

        expect({ claimWaited, cancelWaited }).toEqual({ claimWaited: true, cancelWaited: true })
        expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
        expect(ses.calls).toHaveLength(1)
    })

    it('ends a claim that waits on a row lock at its deadline, so a cancellation commits', async () => {
        const messageId = uuidv4()
        const job = await runningJob()
        await delivery().deliverOnce(attemptOf(messageId, job), provider(THROTTLED).call)
        const pool = new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 500 })
        const tight = delivery({ pool, statementTimeoutMs: 1_000 })
        const rowHolder = await db.connect()
        const ses = provider(ACCEPTED)
        let result: DeliveryResult | undefined
        let cancelled = false
        try {
            const holderPid = await pidOf(rowHolder)
            await rowHolder.query('BEGIN')
            await rowHolder.query('SELECT 1 FROM cyclotron_email_deliveries WHERE message_id = $1 FOR UPDATE', [
                messageId,
            ])
            const claiming = tight.deliverOnce(attemptOf(messageId, job), ses.call)
            expect(await someoneWaitsOn(holderPid)).toBe(true)
            result = await claiming
            cancelled = await cancelCommits(job)
        } finally {
            await rowHolder.query('ROLLBACK')
            rowHolder.release()
            await pool.end()
        }

        expect(result).toMatchObject({ kind: 'not_attempted', reason: 'claim_failed' })
        expect(cancelled).toBe(true)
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
        ['an observer margin shorter than a claim statement', () => ({ observerMarginMs: 1_000 })],
        [
            'a pool that waits longer for a connection than a statement may take',
            () => ({ pool: new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 5_000 }) }),
        ],
    ])('rejects %s', (_, options) => {
        expect(() => delivery(options())).toThrow()
    })
})
