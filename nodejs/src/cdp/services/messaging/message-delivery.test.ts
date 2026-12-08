import { randomUUID as uuidv4 } from 'crypto'
import { readFileSync } from 'fs'
import { join } from 'path'
import { Pool, PoolClient, PoolConfig, QueryConfig, QueryResult } from 'pg'
import pino from 'pino'
import { register } from 'prom-client'
import { Writable } from 'stream'

import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'

import { deadlineRemainingMs } from '../../utils/deadline'
import { SesDeliveryNotice } from './helpers/ses-delivery-notice'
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

type Tap = {
    before?: (config: QueryConfig) => unknown
    loseReply?: (config: QueryConfig) => Promise<boolean> | boolean
}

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
        db = new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 1_000, statement_timeout: 1_000 })
    })

    afterEach(async () => {
        jest.restoreAllMocks()
        await Promise.all(tappedPools.map((pool) => pool.end()))
        tappedPools = []
    })

    afterAll(async () => {
        await db.query(`DROP SCHEMA ${SCHEMA} CASCADE`)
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

    const controlClock = (): { advance: (ms: number) => void; now: () => number } => {
        let now = 0
        const timers: { at: number; controller: AbortController }[] = []
        jest.spyOn(performance, 'now').mockImplementation(() => now)
        jest.spyOn(AbortSignal, 'timeout').mockImplementation((ms) => {
            const controller = new AbortController()
            timers.push({ at: now + ms, controller })
            return controller.signal
        })
        const advance = (ms: number): void => {
            now += ms
            for (const { at, controller } of timers) {
                if (at <= now && !controller.signal.aborted) {
                    controller.abort(new DOMException('The operation was aborted due to timeout', 'TimeoutError'))
                }
            }
        }
        return { advance, now: () => now }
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

    const tappedPool = (tap: Tap, config: PoolConfig = {}): Pool => {
        const pool = new Pool({
            connectionString: SCHEMA_URL,
            connectionTimeoutMillis: 1_000,
            statement_timeout: 1_000,
            ...config,
        })
        const query = pool.query.bind(pool) as (config: QueryConfig) => Promise<unknown>
        Object.assign(pool, {
            query: async (config: QueryConfig): Promise<unknown> => {
                await tap.before?.(config)
                const result = await query(config)
                if (await tap.loseReply?.(config)) {
                    throw new Error('Connection terminated unexpectedly')
                }
                return result
            },
        })
        tappedPools.push(pool)
        return pool
    }

    const writesARow = async (config: QueryConfig): Promise<boolean> => {
        const probe = await db.connect()
        try {
            await probe.query('BEGIN')
            const result = await probe.query({ text: config.text, values: config.values })
            return result.command !== 'SELECT' && (result.rowCount ?? 0) > 0
        } finally {
            await probe.query('ROLLBACK')
            probe.release()
        }
    }

    const pidOf = async (client: PoolClient): Promise<number> =>
        (await client.query<{ pid: number }>('SELECT pg_backend_pid() AS pid')).rows[0].pid

    const endWaitersOn = async (pid: number): Promise<void> => {
        await db.query(
            'SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE $1::int = ANY(pg_blocking_pids(pid))',
            [pid]
        )
        for (let tries = 0; tries < 2_000; tries++) {
            const { rows } = await db.query<{ met: boolean }>(
                'SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE $1::int = ANY(pg_blocking_pids(pid))) AS met',
                [pid]
            )
            if (!rows[0].met) {
                return
            }
        }
        throw new Error('a statement still waits on the lock holder')
    }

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

        const tokens: string[] = []
        const call = (_deadline: AbortSignal, attemptToken: string): Promise<SesSendOutcome> => {
            tokens.push(attemptToken)
            return ses.call()
        }

        const first = await delivery().deliverOnce(attemptOf(messageId, job), call)
        const again = await delivery().deliverOnce(attemptOf(messageId, await resetByJanitor(job)), call)

        expect(first).toEqual({ kind: 'attempted', outcome: ACCEPTED })
        expect(again).toEqual({ kind: 'already_sent', providerMessageId: 'ses-message-1' })
        expect(ses.calls).toHaveLength(1)
        const row = await rowOf(messageId)
        expect(row).toMatchObject({ state: 'sent', attempts: 1, job_id: job.id })
        expect(tokens).toEqual([row!.attempt_token])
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

    it.each<[string, SesSendOutcome, DeliveryResult, number]>([
        ['a refusal', REFUSED, { kind: 'attempted', outcome: ACCEPTED }, 2],
        ['a send', ACCEPTED, { kind: 'already_sent', providerMessageId: 'ses-message-1' }, 1],
        ['an unknown answer', UNKNOWN, { kind: 'already_settled', state: 'unknown' }, 1],
    ])('lets a rerun send again only after %s', async (_, outcome, next, calls) => {
        const messageId = uuidv4()
        const ses = provider(outcome, ACCEPTED)

        await delivery().deliverOnce(attemptOf(messageId, await runningJob()), ses.call)
        const rerun = await delivery().deliverOnce(
            { ...attemptOf(messageId, await runningJob()), rerun: true },
            ses.call
        )

        expect(rerun).toEqual(next)
        expect(ses.calls).toHaveLength(calls)
    })

    it('sends a proven not_sent again until the attempt cap stops it, and a rerun then sends it', async () => {
        const messageId = uuidv4()
        const job = await runningJob()
        const ses = provider(THROTTLED, THROTTLED, ACCEPTED)
        const capped = delivery({ maxProviderAttempts: 2 })

        const results = []
        for (let round = 0; round < 3; round++) {
            results.push(await capped.deliverOnce(attemptOf(messageId, job), ses.call))
        }
        const cappedRow = await rowOf(messageId)
        const retry = await capped.deliverOnce(attemptOf(messageId, await resetByJanitor(job)), ses.call)
        const rerun = await capped.deliverOnce({ ...attemptOf(messageId, await runningJob()), rerun: true }, ses.call)

        expect(results.map((result) => result.kind)).toEqual(['attempted', 'attempted', 'not_attempted'])
        expect(results[2]).toEqual({ kind: 'not_attempted', reason: 'attempt_cap' })
        expect(cappedRow).toMatchObject({ state: 'failed', failed_reason: 'attempt_cap', attempts: 2 })
        expect(retry).toEqual({ kind: 'already_settled', state: 'failed', reason: 'attempt_cap' })
        expect(rerun).toEqual({ kind: 'attempted', outcome: ACCEPTED })
        expect(ses.calls).toHaveLength(3)
        expect(await rowOf(messageId)).toMatchObject({ state: 'sent', attempts: 1 })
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
        [
            'the job belongs to another team',
            (job) => db.query('UPDATE cyclotron_jobs SET team_id = $2 WHERE id = $1', [job.id, TEAM_ID + 1]),
        ],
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

    it('does not send, or touch the row, when another team holds the message id', async () => {
        const messageId = uuidv4()
        await delivery().deliverOnce(attemptOf(messageId, null), provider(ACCEPTED).call)
        const ses = provider(ACCEPTED)

        const result = await delivery().deliverOnce({ ...attemptOf(messageId, null), teamId: TEAM_ID + 1 }, ses.call)

        expect(result).toEqual({ kind: 'not_attempted', reason: 'team_mismatch' })
        expect(ses.calls).toHaveLength(0)
        expect(await rowOf(messageId)).toMatchObject({
            state: 'sent',
            attempts: 1,
            provider_message_id: 'ses-message-1',
        })
    })

    it('does not settle a row that another team holds by the time the provider answers', async () => {
        const messageId = uuidv4()

        await delivery().deliverOnce(attemptOf(messageId, null), async () => {
            await ageRow(messageId, 'team_id = team_id + 1')
            return ACCEPTED
        })

        expect(await rowOf(messageId)).toMatchObject({ state: 'attempt_started', provider_message_id: null })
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
            ['a shorter margin', { observerMarginMs: 4_000 }],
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
            let replyLost = false
            const pool = tappedPool({
                loseReply: async () => !replyLost && (replyLost = (await rowOf(messageId)) !== undefined),
            })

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
            expect(await rowOf(messageId)).toMatchObject({ state: 'failed', failed_reason: 'attempt_cap', attempts: 1 })
        })

        it.each<[string, Partial<MessageDeliveryOptions>, DeliveryResult, SesSendOutcome[], Partial<Row>]>([
            [
                'records it at a cap of one',
                { maxProviderAttempts: 1 },
                { kind: 'not_attempted', reason: 'attempt_cap' },
                [THROTTLED],
                { state: 'failed', failed_reason: 'attempt_cap', attempts: 1 },
            ],
            [
                'records it at the carry limit',
                { maxProviderAttempts: 2, maxCarriedTokens: 1 },
                { kind: 'not_attempted', reason: 'retries_exhausted' },
                [THROTTLED],
                { state: 'not_sent', attempts: 1 },
            ],
            [
                'sends again under a cap of two',
                { maxProviderAttempts: 2 },
                { kind: 'attempted', outcome: ACCEPTED },
                [THROTTLED, ACCEPTED],
                { state: 'sent', attempts: 2 },
            ],
        ])('counts a not_sent it could not settle as an attempt, and %s', async (_, retry, expected, calls, row) => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(THROTTLED, ACCEPTED)
            let failing = false
            const pool = tappedPool({ before: () => failing && neverSent() })

            const first = await delivery({ pool, maxProviderAttempts: retry.maxProviderAttempts }).deliverOnce(
                attemptOf(messageId, job),
                () => {
                    failing = true
                    return ses.call()
                }
            )
            const unsettled = await rowOf(messageId)
            const next = await delivery(retry).deliverOnce(attemptOf(messageId, job, carryOf(first)), ses.call)

            expect(first).toEqual({
                kind: 'attempted',
                outcome: THROTTLED,
                carry: { uncalledTokens: [], unsentTokens: [unsettled?.attempt_token] },
            })
            expect(unsettled).toMatchObject({ state: 'attempt_started', attempts: 1 })
            expect(next).toEqual(expected)
            expect(ses.calls).toEqual(calls)
            expect(await rowOf(messageId)).toMatchObject(row)
        })

        it('keeps the carry when it cannot record a not_sent at the carry limit', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(THROTTLED)
            const options = { maxProviderAttempts: 2, maxCarriedTokens: 1 }
            let failing = false
            const settleFails = tappedPool({ before: () => failing && neverSent() })
            const first = await delivery({ ...options, pool: settleFails }).deliverOnce(
                attemptOf(messageId, job),
                () => {
                    failing = true
                    return ses.call()
                }
            )
            const writesFail = tappedPool({ before: async (config) => (await writesARow(config)) && neverSent() })

            const kept = await delivery({ ...options, pool: writesFail }).deliverOnce(
                attemptOf(messageId, job, carryOf(first)),
                ses.call
            )
            const exhausted = await delivery(options).deliverOnce(attemptOf(messageId, job, carryOf(kept)), ses.call)

            expect(kept).toEqual({ kind: 'not_attempted', reason: 'claim_failed', carry: carryOf(first) })
            expect(exhausted).toEqual({ kind: 'not_attempted', reason: 'retries_exhausted' })
            expect(ses.calls).toHaveLength(1)
            expect(await rowOf(messageId)).toMatchObject({ state: 'not_sent', attempts: 1 })
        })

        it('reports unknown when an observer seals the row before a capped not_sent is recorded', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(THROTTLED)
            let failing = false
            const settleFails = tappedPool({ before: () => failing && neverSent() })
            const first = await delivery({ pool: settleFails, maxProviderAttempts: 1 }).deliverOnce(
                attemptOf(messageId, job),
                () => {
                    failing = true
                    return ses.call()
                }
            )
            let observed: DeliveryResult | undefined
            const observerFirst = tappedPool({
                before: async (config) => {
                    if (!observed && (await writesARow(config))) {
                        await ageRow(messageId, `deadline_at = NOW() - interval '1 minute'`)
                        observed = await delivery().deliverOnce(attemptOf(messageId, job), ses.call)
                    }
                },
            })

            const next = await delivery({ pool: observerFirst, maxProviderAttempts: 1 }).deliverOnce(
                attemptOf(messageId, job, carryOf(first)),
                ses.call
            )

            expect(observed).toEqual({ kind: 'already_settled', state: 'unknown' })
            expect(next).toEqual({ kind: 'already_settled', state: 'unknown' })
            expect(ses.calls).toHaveLength(1)
            expect(await rowOf(messageId)).toMatchObject({ state: 'unknown', unknown_by: 'observer' })
        })

        it('does not send when the database cannot be reached', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const unreachable = new Pool({
                connectionString: 'postgres://posthog:posthog@127.0.0.1:1/none',
                connectionTimeoutMillis: 1_000,
                statement_timeout: 1_000,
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
            const pool = tappedPool({ before: async (config) => (await writesARow(config)) && neverSent() })
            const capped = delivery({ pool, maxCarriedTokens: 2 })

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

        const holdFirstStatementOf = (
            messageId: string,
            config: PoolConfig
        ): { pool: Pool; holding: Promise<void>; release: () => void } => {
            let release: () => void = () => undefined
            let reached: () => void = () => undefined
            const released = new Promise<void>((resolve) => (release = resolve))
            const holding = new Promise<void>((resolve) => (reached = resolve))
            let held = false
            const pool = tappedPool(
                {
                    before: async (query) => {
                        if (!held && query.values?.includes(messageId)) {
                            held = true
                            reached()
                            await released
                        }
                    },
                },
                config
            )
            return { pool, holding, release }
        }

        it('refuses a statement slot that stays held past the deadline, and carries no token for it', async () => {
            const holdingMessageId = uuidv4()
            const holdingJob = await runningJob()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const { pool, holding, release } = holdFirstStatementOf(holdingMessageId, {
                connectionTimeoutMillis: 10,
                statement_timeout: 100,
            })
            const oneSlot = delivery({ pool, statementSlots: 1, statementTimeoutMs: 100 })
            const clock = controlClock()

            const holder = oneSlot.deliverOnce(attemptOf(holdingMessageId, holdingJob), provider(ACCEPTED).call)
            let starved: DeliveryResult | undefined
            try {
                await holding
                const starving = oneSlot.deliverOnce(attemptOf(uuidv4(), job), ses.call)
                await new Promise(setImmediate)
                clock.advance(100)
                const pending = new Promise<undefined>((resolve) => setImmediate(() => resolve(undefined)))
                starved = await Promise.race([starving, pending])
            } finally {
                release()
                await holder
            }

            expect(starved).toEqual({ kind: 'not_attempted', reason: 'claim_failed', carry: NO_CARRY })
            expect(ses.calls).toHaveLength(0)
        })

        it('refuses a statement slot that frees up too late for a pool checkout, and carries no token for it', async () => {
            const holdingMessageId = uuidv4()
            const holdingJob = await runningJob()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const { pool, holding, release } = holdFirstStatementOf(holdingMessageId, { connectionTimeoutMillis: 100 })
            const oneSlot = delivery({ pool, statementSlots: 1, statementTimeoutMs: 1_000, observerMarginMs: 2_000 })
            const clock = controlClock()

            const holder = oneSlot.deliverOnce(attemptOf(holdingMessageId, holdingJob), provider(ACCEPTED).call)
            await holding
            const starving = oneSlot.deliverOnce(attemptOf(uuidv4(), job), ses.call)
            await new Promise(setImmediate)
            clock.advance(950)
            release()
            const starved = await starving
            await holder

            expect(starved).toEqual({ kind: 'not_attempted', reason: 'claim_failed', carry: NO_CARRY })
            expect(ses.calls).toHaveLength(0)
        })
    })

    describe('when a claim packet reaches the database late', () => {
        const lateFirstWrite = (): { pool: Pool; replay: () => Promise<unknown> } => {
            let late: QueryConfig | undefined
            const pool = tappedPool({
                before: async (config) => {
                    if (!late && (await writesARow(config))) {
                        late = config
                        neverSent()
                    }
                },
            })
            return { pool, replay: () => db.query({ text: late!.text, values: late!.values }) }
        }

        it('ignores a first claim that lands after a retry settled the message', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(THROTTLED)
            const { pool, replay } = lateFirstWrite()

            const timedOut = await delivery({ pool }).deliverOnce(attemptOf(messageId, job), ses.call)
            await delivery().deliverOnce(attemptOf(messageId, job, carryOf(timedOut)), ses.call)
            const settled = await rowOf(messageId)

            await replay()

            expect(settled).toMatchObject({ state: 'not_sent', attempts: 1 })
            expect(await rowOf(messageId)).toEqual(settled)
            expect(ses.calls).toHaveLength(1)
        })

        it('ignores a takeover that lands after a retry moved the attempt token on', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(THROTTLED)
            await delivery().deliverOnce(attemptOf(messageId, job), ses.call)
            const { pool, replay } = lateFirstWrite()

            const timedOut = await delivery({ pool }).deliverOnce(attemptOf(messageId, job), ses.call)
            await delivery().deliverOnce(attemptOf(messageId, job, carryOf(timedOut)), ses.call)
            const settled = await rowOf(messageId)

            await replay()

            expect(settled).toMatchObject({ state: 'not_sent', attempts: 2 })
            expect(await rowOf(messageId)).toEqual(settled)
            expect(ses.calls).toHaveLength(2)
        })
    })

    describe('attempt window', () => {
        const WINDOW = 10_000

        const slowDatabase = (
            queryMs: number,
            afterClaim?: { messageId: string; run: () => unknown },
            clock = controlClock()
        ): Pool => {
            return tappedPool({
                before: async () => {
                    if (afterClaim && (await rowOf(afterClaim.messageId))) {
                        await afterClaim.run()
                    }
                    clock.advance(queryMs)
                },
            })
        }

        it.each([
            ['a slow claim leaves the provider only the rest of the window', 9_000, 1_000],
            ['a quick claim leaves the provider the whole window', 0, WINDOW],
        ])('%s', async (_, claimMs, providerMs) => {
            const clock = controlClock()
            const pool = slowDatabase(claimMs, undefined, clock)
            let remainingMs: number | undefined
            const abortedAfter: boolean[] = []

            await delivery({ pool }).deliverOnce(attemptOf(uuidv4(), await runningJob()), (deadline) => {
                remainingMs = deadlineRemainingMs(deadline)
                clock.advance(providerMs - 1)
                abortedAfter.push(deadline.aborted)
                clock.advance(1)
                abortedAfter.push(deadline.aborted)
                return Promise.resolve(ACCEPTED)
            })

            expect(remainingMs).toBe(providerMs)
            expect(abortedAfter).toEqual([false, true])
        })

        it('releases a claim that used up the window without calling the provider, and returns its attempt', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)

            const stalled = await delivery({ pool: slowDatabase(WINDOW), maxProviderAttempts: 1 }).deliverOnce(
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
            let observed: DeliveryResult | undefined
            const pool = slowDatabase(WINDOW, {
                messageId,
                run: async () => {
                    await ageRow(messageId, `deadline_at = NOW() - interval '1 minute'`)
                    observed = await delivery().deliverOnce(attemptOf(messageId, job), ses.call)
                },
            })

            const stalled = await delivery({ pool }).deliverOnce(attemptOf(messageId, job), ses.call)
            const next = await delivery().deliverOnce(attemptOf(messageId, job, carryOf(stalled)), ses.call)

            expect(observed).toEqual({ kind: 'already_settled', state: 'unknown' })
            expect(stalled).toEqual({ kind: 'not_attempted', reason: 'claim_failed', carry: NO_CARRY })
            expect(next).toEqual({ kind: 'already_settled', state: 'unknown' })
            expect(ses.calls).toHaveLength(0)
            expect(await rowOf(messageId)).toMatchObject({ state: 'unknown', unknown_by: 'observer', attempts: 1 })
        })

        it('carries the token of a stalled claim it could not release, so a cap of one still sends once', async () => {
            const messageId = uuidv4()
            const job = await runningJob()
            const ses = provider(ACCEPTED)
            const pool = slowDatabase(WINDOW, { messageId, run: neverSent })

            const stalled = await delivery({ pool, maxProviderAttempts: 1 }).deliverOnce(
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
        const holderPid = await pidOf(rowHolder)
        try {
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
        const pool = new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 500 })
        tappedPools.push(pool)
        const tight = delivery({ pool, statementTimeoutMs: 1_000, observerMarginMs: 2_000 })
        const rowHolder = await db.connect()
        const ses = provider(ACCEPTED)
        let result: DeliveryResult | undefined
        const holderPid = await pidOf(rowHolder)
        try {
            await rowHolder.query('BEGIN')
            await rowHolder.query('SELECT 1 FROM cyclotron_email_deliveries WHERE message_id = $1 FOR UPDATE', [
                messageId,
            ])
            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
            const claiming = tight.deliverOnce(attemptOf(messageId, job), ses.call)
            expect(await someoneWaitsOn(holderPid)).toBe(true)
            await jest.advanceTimersByTimeAsync(600)
            jest.useRealTimers()
            const pending = new Promise<undefined>((resolve) => setImmediate(() => resolve(undefined)))
            result = await Promise.race([claiming, pending])
        } finally {
            jest.useRealTimers()
            await endWaitersOn(holderPid)
            await rowHolder.query('ROLLBACK')
            rowHolder.release()
        }

        expect(result).toMatchObject({ kind: 'not_attempted', reason: 'claim_failed' })
        expect(ses.calls).toHaveLength(0)
    })

    describe('reclaim', () => {
        const keyFor = (jobId: string, createdAt = 'NOW()'): Promise<unknown> =>
            db.query(
                `INSERT INTO cyclotron_idempotency_keys (id, team_id, fingerprint, expires_at, created_at)
                 VALUES ($1, $2, 'fingerprint', NOW() + interval '7 days', ${createdAt})`,
                [jobId, TEAM_ID]
            )

        it('answers a reset job from the row when its key was stamped ahead of the database clock', async () => {
            const messageId = uuidv4()
            await keyFor(messageId, `NOW() + interval '1 minute'`)
            const job = await runningJob(messageId)
            const ses = provider(ACCEPTED)

            await delivery().deliverOnce(attemptOf(messageId, job), ses.call)
            const again = await delivery().deliverOnce(attemptOf(messageId, await resetByJanitor(job)), ses.call)

            expect(again).toEqual({ kind: 'already_sent', providerMessageId: 'ses-message-1' })
            expect(ses.calls).toHaveLength(1)
        })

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

    describe('reconciling an SES notice', () => {
        type NoticeRowState = { state: string; unknown_by: string | null; provider_message_id: string | null }

        const noticeFor = async (
            messageId: string,
            overrides: Partial<SesDeliveryNotice> = {}
        ): Promise<SesDeliveryNotice> => {
            const row = (
                await db.query<{ attempt_token: string; attempt_started_at: string }>(
                    'SELECT attempt_token, attempt_started_at FROM cyclotron_email_deliveries WHERE message_id = $1',
                    [messageId]
                )
            ).rows[0]
            return {
                messageId,
                attemptToken: row.attempt_token,
                teamId: TEAM_ID,
                providerMessageId: 'ses-message-1',
                mailTimestamp: new Date(row.attempt_started_at),
                eventType: 'Send',
                ...overrides,
            }
        }

        const settledWith = async (outcome: SesSendOutcome): Promise<string> => {
            const messageId = uuidv4()
            await delivery().deliverOnce(attemptOf(messageId, await runningJob()), provider(outcome).call)
            return messageId
        }

        const stateOf = async (messageId: string): Promise<NoticeRowState & { settled_at: string | null }> =>
            (
                await db.query<NoticeRowState & { settled_at: string | null }>(
                    `SELECT state, unknown_by, provider_message_id, settled_at
                       FROM cyclotron_email_deliveries WHERE message_id = $1`,
                    [messageId]
                )
            ).rows[0]

        const countsByLabel = async (): Promise<Map<string, number>> => {
            const counts = new Map<string, number>()
            for (const { labels, value } of (
                await register.getSingleMetric('cdp_email_delivery_reconcile_total')!.get()
            ).values) {
                counts.set(`${labels.outcome} ${labels.event_type}`, value)
            }
            return counts
        }

        const outcomesSince = async (before: Map<string, number>): Promise<string[]> =>
            [...(await countsByLabel())]
                .flatMap(([outcome, count]) => Array(count - (before.get(outcome) ?? 0)).fill(outcome))
                .sort()

        const outcomesOf = async (run: () => Promise<unknown>): Promise<string[]> => {
            const before = await countsByLabel()
            await run()
            return outcomesSince(before)
        }

        const reconciling = (notice: SesDeliveryNotice): Promise<string[]> =>
            outcomesOf(() => delivery().reconcileSesNotice(notice))

        const errorsLoggedBy = async (run: () => Promise<unknown>): Promise<Record<string, unknown>[]> => {
            let output = ''
            const sink = new Writable({
                write(chunk, _encoding, callback) {
                    output += chunk.toString()
                    callback()
                },
            })
            const real = logger as unknown as { pino: pino.Logger }
            const pinoBefore = real.pino
            real.pino = pino({ level: 'debug' }, sink)
            try {
                await run()
            } finally {
                real.pino = pinoBefore
            }
            return output
                .split('\n')
                .filter(Boolean)
                .map((line) => parseJSON(line))
                .filter((record) => record.level === pino.levels.values.error)
        }

        const twoWaitOn = async (pid: number, settledEarly: () => boolean): Promise<void> => {
            for (let tries = 0; tries < 2_000 && !settledEarly(); tries++) {
                const { rows } = await db.query<{ waiting: number }>(
                    `WITH RECURSIVE waiter(pid) AS (
                         SELECT pid FROM pg_stat_activity WHERE $1::int = ANY(pg_blocking_pids(pid))
                         UNION
                         SELECT a.pid FROM pg_stat_activity a JOIN waiter w ON w.pid = ANY(pg_blocking_pids(a.pid)))
                     SELECT count(*)::int AS waiting FROM waiter`,
                    [pid]
                )
                if (rows[0].waiting >= 2) {
                    return
                }
            }
            throw new Error('the two notices did not both wait on the lock holder')
        }

        it.each([null, 'observer'])('marks an unknown delivery sent, unknown_by %s', async (unknownBy) => {
            const messageId = await settledWith(UNKNOWN)
            await ageRow(messageId, unknownBy ? `unknown_by = 'observer'` : 'unknown_by = NULL')
            const ses = provider(ACCEPTED)

            const outcomes = await reconciling(await noticeFor(messageId))
            const again = await delivery().deliverOnce(attemptOf(messageId, await runningJob()), ses.call)

            expect(outcomes).toEqual(['reconciled Send'])
            expect(await stateOf(messageId)).toMatchObject({
                state: 'sent',
                unknown_by: null,
                provider_message_id: 'ses-message-1',
            })
            expect(again).toEqual({ kind: 'already_sent', providerMessageId: 'ses-message-1' })
            expect(ses.calls).toHaveLength(0)
        })

        it('marks an attempt sent when its notice arrives before the worker settles, and no observer reopens it', async () => {
            const messageId = uuidv4()
            const job = await runningJob()

            let first: DeliveryResult | undefined
            const outcomes = await outcomesOf(async () => {
                first = await delivery().deliverOnce(attemptOf(messageId, job), async () => {
                    await delivery().reconcileSesNotice(await noticeFor(messageId))
                    return UNKNOWN
                })
            })
            await ageRow(messageId, `deadline_at = NOW() - interval '1 minute'`)
            const ses = provider(ACCEPTED)
            const again = await delivery().deliverOnce(attemptOf(messageId, await resetByJanitor(job)), ses.call)

            expect(outcomes).toEqual(['reconciled Send'])
            expect(first).toEqual({ kind: 'attempted', outcome: { kind: 'accepted', messageId: 'ses-message-1' } })
            expect(again).toEqual({ kind: 'already_sent', providerMessageId: 'ses-message-1' })
            expect(ses.calls).toHaveLength(0)
            expect(await stateOf(messageId)).toMatchObject({ state: 'sent', unknown_by: null })
        })

        it('skips a notice whose deadline has passed, counts it, and leaves the row alone', async () => {
            const messageId = await settledWith(UNKNOWN)

            const outcomes = await outcomesOf(() =>
                noticeFor(messageId).then((notice) => delivery().reconcileSesNotice(notice, AbortSignal.abort()))
            )

            expect(outcomes).toEqual(['skipped Send'])
            expect(await stateOf(messageId)).toMatchObject({ state: 'unknown' })
        })

        it('skips the follow-up read when the deadline passes while its update waits', async () => {
            const messageId = await settledWith(UNKNOWN)
            const notice = await noticeFor(messageId, { providerMessageId: 'ses-2' })
            const issued: string[] = []
            const pool = tappedPool({ before: (config) => issued.push(config.text) }, { statement_timeout: undefined })
            const patient = delivery({
                pool,
                attemptTimeoutMs: 1_000,
                statementTimeoutMs: 5_000,
                observerMarginMs: 10_000,
            })
            const deadline = new AbortController()
            const before = await countsByLabel()
            const holder = await db.connect()
            let call: Promise<void> = Promise.resolve()
            let blocked = false
            try {
                await holder.query('BEGIN')
                await holder.query(
                    `UPDATE cyclotron_email_deliveries SET state = 'sent', provider_message_id = 'ses-1'
                      WHERE message_id = $1`,
                    [messageId]
                )
                call = patient.reconcileSesNotice(notice, deadline.signal)
                blocked = await someoneWaitsOn(await pidOf(holder))
                deadline.abort()
                await holder.query('COMMIT')
            } finally {
                holder.release(true)
                await Promise.allSettled([call])
            }

            await call
            expect(blocked).toBe(true)
            expect(await outcomesSince(before)).toEqual(['skipped Send'])
            expect(issued.filter((text) => text.trimStart().startsWith('SELECT'))).toEqual([])
        })

        it('skips a notice whose deadline passes while it waits for a statement slot, and sends it no SQL', async () => {
            const blockedId = await settledWith(UNKNOWN)
            const waitingId = await settledWith(UNKNOWN)
            const blockedNotice = await noticeFor(blockedId, { providerMessageId: 'ses-2' })
            const waitingNotice = await noticeFor(waitingId)
            const issuedFor: unknown[] = []
            const pool = tappedPool(
                { before: (config) => issuedFor.push(config.values?.[0]) },
                { statement_timeout: undefined }
            )
            const oneSlot = delivery({
                pool,
                statementSlots: 1,
                attemptTimeoutMs: 1_000,
                statementTimeoutMs: 5_000,
                observerMarginMs: 10_000,
            })
            const deadline = new AbortController()
            const before = await countsByLabel()
            const holder = await db.connect()
            const calls: Promise<void>[] = []
            let blocked = false
            try {
                await holder.query('BEGIN')
                await holder.query(
                    `UPDATE cyclotron_email_deliveries SET state = 'sent', provider_message_id = 'ses-1'
                      WHERE message_id = $1`,
                    [blockedId]
                )
                calls.push(oneSlot.reconcileSesNotice(blockedNotice))
                blocked = await someoneWaitsOn(await pidOf(holder))
                calls.push(oneSlot.reconcileSesNotice(waitingNotice, deadline.signal))
                deadline.abort()
                await calls[1]
                await holder.query('COMMIT')
            } finally {
                holder.release(true)
                await Promise.allSettled(calls)
            }

            await Promise.all(calls)
            expect(blocked).toBe(true)
            expect(await outcomesSince(before)).toEqual(['conflict Send', 'skipped Send'])
            expect(issuedFor.filter((id) => id === waitingId)).toEqual([])
            expect(await stateOf(waitingId)).toMatchObject({ state: 'unknown' })
        })

        it('answers a repeated notice as a duplicate and leaves the row as the first notice left it', async () => {
            const messageId = await settledWith(UNKNOWN)
            const notice = await noticeFor(messageId)

            const first = await reconciling(notice)
            const afterFirst = await stateOf(messageId)
            let second: string[] = []
            const errors = await errorsLoggedBy(async () => {
                second = await reconciling({ ...notice, eventType: 'Delivery' })
            })

            expect([first, second]).toEqual([['reconciled Send'], ['duplicate Delivery']])
            expect(await stateOf(messageId)).toEqual(afterFirst)
            expect(errors).toEqual([])
        })

        it('fills in a missing provider id on a sent delivery', async () => {
            const messageId = await settledWith(ACCEPTED)
            await ageRow(messageId, 'provider_message_id = NULL')

            const outcomes = await reconciling(await noticeFor(messageId, { providerMessageId: 'ses-2' }))

            expect(outcomes).toEqual(['reconciled Send'])
            expect(await stateOf(messageId)).toMatchObject({ state: 'sent', provider_message_id: 'ses-2' })
        })

        it('keeps the first provider id when a notice with another id follows', async () => {
            const messageId = await settledWith(UNKNOWN)
            const first = await noticeFor(messageId, { providerMessageId: 'ses-1' })

            const outcomes = [await reconciling(first)]
            const errors = await errorsLoggedBy(async () => {
                outcomes.push(await reconciling({ ...first, providerMessageId: 'ses-2' }))
            })

            expect(outcomes).toEqual([['reconciled Send'], ['conflict Send']])
            expect(await stateOf(messageId)).toMatchObject({ state: 'sent', provider_message_id: 'ses-1' })
            expect(errors).toEqual([
                expect.objectContaining({
                    msg: expect.stringContaining('An SES notice contradicts the recorded email delivery'),
                    deliveryKey: messageId,
                    teamId: TEAM_ID,
                    state: 'sent',
                    existingProviderMessageId: 'ses-1',
                    incomingProviderMessageId: 'ses-2',
                }),
            ])
        })

        it('keeps one provider id when two notices with different ids wait on the same row', async () => {
            const messageId = await settledWith(UNKNOWN)
            const first = await noticeFor(messageId, { providerMessageId: 'ses-1' })
            const pool = new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 1_000 })
            tappedPools.push(pool)
            const patient = delivery({
                pool,
                attemptTimeoutMs: 1_000,
                statementTimeoutMs: 5_000,
                observerMarginMs: 10_000,
            })
            const before = await countsByLabel()
            const holder = await db.connect()
            let calls: Promise<void>[] = []
            let settledEarly = false
            try {
                await holder.query('BEGIN')
                await holder.query('SELECT 1 FROM cyclotron_email_deliveries WHERE message_id = $1 FOR UPDATE', [
                    messageId,
                ])
                calls = [
                    patient.reconcileSesNotice(first),
                    patient.reconcileSesNotice({ ...first, providerMessageId: 'ses-2' }),
                ]
                void Promise.race(calls)
                    .finally(() => (settledEarly = true))
                    .catch(() => undefined)
                await twoWaitOn(await pidOf(holder), () => settledEarly)
                await holder.query('COMMIT')
            } finally {
                holder.release(true)
                await Promise.allSettled(calls)
            }

            await Promise.all(calls)
            expect(await outcomesSince(before)).toEqual(['conflict Send', 'reconciled Send'])
            expect(['ses-1', 'ses-2']).toContain((await stateOf(messageId)).provider_message_id)
        })

        it.each<[string, SesSendOutcome]>([
            ['not_sent', THROTTLED],
            ['failed', REFUSED],
        ])('reports a notice for an attempt recorded as %s and leaves the row', async (_, outcome) => {
            const messageId = await settledWith(outcome)
            const before = await stateOf(messageId)

            const notice = await noticeFor(messageId, { eventType: 'Delivery' })
            let outcomes: string[] = []
            const errors = await errorsLoggedBy(async () => {
                outcomes = await reconciling(notice)
            })

            expect(outcomes).toEqual(['unexpected_state Delivery'])
            expect(await stateOf(messageId)).toEqual(before)
            expect(errors).toEqual([
                expect.objectContaining({
                    deliveryKey: messageId,
                    eventType: 'Delivery',
                    state: before.state,
                    incomingProviderMessageId: 'ses-message-1',
                }),
            ])
        })

        it.each<[string, string, (notice: SesDeliveryNotice) => Partial<SesDeliveryNotice>]>([
            ['another team', 'ignored', () => ({ teamId: TEAM_ID + 1 })],
            ['another attempt', 'ignored', () => ({ attemptToken: uuidv4() })],
            ['another message', 'ignored', () => ({ messageId: uuidv4() })],
            [
                'a mail timestamp more than 60 seconds before the attempt',
                'ignored',
                ({ mailTimestamp }) => ({ mailTimestamp: new Date(mailTimestamp.getTime() - 61_000) }),
            ],
            [
                'a mail timestamp less than 60 seconds before the attempt',
                'reconciled',
                ({ mailTimestamp }) => ({ mailTimestamp: new Date(mailTimestamp.getTime() - 59_000) }),
            ],
        ])('answers a notice for %s with %s', async (_, expected, change) => {
            const messageId = await settledWith(UNKNOWN)
            const notice = await noticeFor(messageId)

            const outcomes = await reconciling({ ...notice, ...change(notice) })

            expect(outcomes).toEqual([`${expected} Send`])
            expect((await stateOf(messageId)).state).toBe(expected === 'reconciled' ? 'sent' : 'unknown')
        })

        it('ignores a late notice of an earlier generation after the message id was reclaimed', async () => {
            const messageId = uuidv4()
            await db.query(
                `INSERT INTO cyclotron_idempotency_keys (id, team_id, fingerprint, expires_at, created_at)
                 VALUES ($1, $2, 'fingerprint', NOW() + interval '7 days', NOW())`,
                [messageId, TEAM_ID]
            )
            await delivery().deliverOnce(attemptOf(messageId, await runningJob(messageId)), provider(ACCEPTED).call)
            const earlier = await noticeFor(messageId, { providerMessageId: 'ses-earlier' })
            await finishJob({ id: messageId, lockId: '' })
            await db.query(
                `UPDATE cyclotron_idempotency_keys SET created_at = (
                     SELECT attempt_started_at + interval '1 second' FROM cyclotron_email_deliveries WHERE message_id = $1)
                 WHERE id = $1`,
                [messageId]
            )
            await delivery().deliverOnce(attemptOf(messageId, await runningJob(messageId)), provider(UNKNOWN).call)

            const outcomes = await reconciling(earlier)

            expect(outcomes).toEqual(['ignored Send'])
            expect(await stateOf(messageId)).toMatchObject({ state: 'unknown', provider_message_id: null })
        })
    })

    it('leaves expires_at alone on a settle', async () => {
        const messageId = uuidv4()
        let claimedExpiry: Date | undefined

        await delivery().deliverOnce(attemptOf(messageId, null), async () => {
            claimedExpiry = (await rowOf(messageId))?.expires_at
            return ACCEPTED
        })

        expect(claimedExpiry).toBeDefined()
        expect((await rowOf(messageId))?.expires_at).toEqual(claimedExpiry)
    })

    it('gives up a sweep that waits on a locked table', async () => {
        const pool = new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 500 })
        tappedPools.push(pool)
        const tight = delivery({ pool, statementTimeoutMs: 1_000, observerMarginMs: 2_000 })
        const locker = await db.connect()
        const lockerPid = await pidOf(locker)
        try {
            await locker.query('BEGIN')
            await locker.query('LOCK TABLE cyclotron_email_deliveries IN ACCESS EXCLUSIVE MODE')
            jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
            const outcome = tight.sweepExpired(10).then(
                () => 'resolved',
                (error: Error) => error.message
            )
            expect(await someoneWaitsOn(lockerPid)).toBe(true)
            await jest.advanceTimersByTimeAsync(600)
            jest.useRealTimers()
            const pending = new Promise((resolve) => setImmediate(() => resolve('still waiting')))
            expect(await Promise.race([outcome, pending])).toBe('Query read timeout')
        } finally {
            jest.useRealTimers()
            await endWaitersOn(lockerPid)
            await locker.query('ROLLBACK')
            locker.release()
        }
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

        it.each([0, -1, 1.5, NaN, 10_001])('rejects a sweep batch size of %s', async (batchSize) => {
            await expect(delivery().sweepExpired(batchSize)).rejects.toThrow(/batchSize/)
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

    it.each<[string, () => Partial<MessageDeliveryOptions>, RegExp]>([
        [
            'an attempt window that a janitor reset could overtake',
            () => ({ attemptTimeoutMs: 15_000, observerMarginMs: 5_000 }),
            /must fit in/,
        ],
        ['an attempt window that is not positive', () => ({ attemptTimeoutMs: -1 }), /attemptTimeoutMs/],
        ['an attempt window that is not a number', () => ({ attemptTimeoutMs: NaN }), /attemptTimeoutMs/],
        ['a fractional statement timeout', () => ({ statementTimeoutMs: 1_999.5 }), /statementTimeoutMs/],
        ['a fractional attempt window', () => ({ attemptTimeoutMs: 9_999.5 }), /attemptTimeoutMs/],
        ['no provider attempt', () => ({ maxProviderAttempts: 0 }), /maxProviderAttempts/],
        ['a fractional attempt cap', () => ({ maxProviderAttempts: 1.5 }), /maxProviderAttempts/],
        [
            'an attempt cap the stored counter cannot hold',
            () => ({ maxProviderAttempts: 32_768 }),
            /maxProviderAttempts/,
        ],
        [
            'a statement timeout too short for a round trip',
            () => ({
                statementTimeoutMs: 2,
                observerMarginMs: 5_000,
                pool: new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: 1 }),
            }),
            /connection timeout/,
        ],
        [
            'a connection timeout that is not a number',
            () => ({ pool: new Pool({ connectionString: SCHEMA_URL, connectionTimeoutMillis: NaN }) }),
            /connection timeout/,
        ],
        [
            'a pool that can wait forever for a connection',
            () => ({ pool: new Pool({ connectionString: SCHEMA_URL, statement_timeout: 1_000 }) }),
            /connection timeout/,
        ],
        [
            'a pool whose checkout may take most of the statement budget',
            () => ({
                pool: new Pool({
                    connectionString: SCHEMA_URL,
                    connectionTimeoutMillis: 1_500,
                    statement_timeout: 1_000,
                }),
            }),
            /connection timeout/,
        ],
        [
            'a pool that waits longer for a connection than a statement may take',
            () => ({
                pool: new Pool({
                    connectionString: SCHEMA_URL,
                    connectionTimeoutMillis: 5_000,
                    statement_timeout: 1_000,
                }),
            }),
            /connection timeout/,
        ],
        ['more slots than the pool has connections', () => ({ statementSlots: 9 }), /fit in the pool/],
        ['an observer margin shorter than every settle try', () => ({ observerMarginMs: 3_000 }), /observer margin/],
    ])('rejects %s', (_, options, reason) => {
        expect(() => delivery(options())).toThrow(reason)
    })
})
