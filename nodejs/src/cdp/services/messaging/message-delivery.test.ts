import { Pool, PoolClient } from 'pg'
import { register } from 'prom-client'
import { v7 as uuidv7 } from 'uuid'

import { DeliveryMode, DeliveryResult, MessageDelivery, MessageDeliveryAttempt } from './message-delivery'
import { SesSendOutcome } from './ses-transport'

const DB_URL = 'postgres://posthog:posthog@localhost:5432/test_cyclotron_node'
const SCHEMA = 'message_delivery_test'
const TABLES = ['cyclotron_jobs', 'cyclotron_idempotency_keys', 'cyclotron_email_deliveries']
const SCHEMA_URL = `${DB_URL}?options=${encodeURIComponent(`-c search_path=${SCHEMA}`)}`
const TEAM_ID = 2

const ACCEPTED: SesSendOutcome = { kind: 'accepted', messageId: 'ses-message-1' }
const THROTTLED: SesSendOutcome = {
    kind: 'not_sent',
    reason: 'throttled',
    errorName: 'TooManyRequestsException',
    message: 'slow down',
}
const BEFORE_CONNECT: SesSendOutcome = { kind: 'not_sent', reason: 'before_connect', message: 'getaddrinfo failed' }
const REFUSED: SesSendOutcome = { kind: 'refused', errorName: 'MessageRejected', message: 'address is not verified' }
const UNKNOWN: SesSendOutcome = { kind: 'unknown', message: 'SES did not answer' }

type DeliveryRow = {
    state: string
    unknown_by: string | null
    failed_reason: string | null
    attempts: number
    provider_message_id: string | null
    job_id: string
    settled_at: string
}

describe('MessageDelivery', () => {
    let pool: Pool

    beforeAll(async () => {
        const admin = new Pool({ connectionString: DB_URL })
        await admin.query(`DROP SCHEMA IF EXISTS ${SCHEMA} CASCADE`)
        await admin.query(`CREATE SCHEMA ${SCHEMA}`)
        for (const table of TABLES) {
            await admin.query(`CREATE TABLE ${SCHEMA}.${table} (LIKE public.${table} INCLUDING ALL)`)
        }
        await admin.end()
        pool = new Pool({ connectionString: SCHEMA_URL })
    })

    afterAll(async () => {
        await pool.query(`DROP SCHEMA ${SCHEMA} CASCADE`)
        await pool.end()
    })

    const delivery = (mode: DeliveryMode, overrides: Partial<ConstructorParameters<typeof MessageDelivery>[0]> = {}) =>
        new MessageDelivery({
            pool,
            modeOf: () => mode,
            observerMarginMs: 0,
            claimRetryDelayMs: 1_000,
            maxNotAttemptedRetries: 2,
            ...overrides,
        })

    const runningJob = async (): Promise<{ jobId: string; lockId: string }> => {
        const jobId = uuidv7()
        const lockId = uuidv7()
        await pool.query(
            `INSERT INTO cyclotron_jobs (id, team_id, queue_name, status, priority, scheduled, created, last_transition, lock_id)
             VALUES ($1, $2, 'email', 'running', 0, NOW(), NOW(), NOW(), $3)`,
            [jobId, TEAM_ID, lockId]
        )
        return { jobId, lockId }
    }

    const attemptFor = async (
        messageId: string,
        overrides: Partial<MessageDeliveryAttempt> = {}
    ): Promise<MessageDeliveryAttempt> => ({
        messageId,
        teamId: TEAM_ID,
        ...(await runningJob()),
        callDeadlineAt: new Date(Date.now() + 60_000),
        claimTimeoutMs: 5_000,
        ...overrides,
    })

    const provider = (...outcomes: SesSendOutcome[]) => {
        const sent: number[] = []
        return {
            sent,
            call: (): Promise<SesSendOutcome> => {
                sent.push(sent.length + 1)
                return Promise.resolve(outcomes[Math.min(sent.length, outcomes.length) - 1])
            },
        }
    }

    const heldProvider = () => {
        let started: () => void = () => {}
        let answer: (outcome: SesSendOutcome) => void = () => {}
        const startedPromise = new Promise<void>((resolve) => (started = resolve))
        return {
            started: startedPromise,
            answer: (outcome: SesSendOutcome) => answer(outcome),
            call: (): Promise<SesSendOutcome> => {
                started()
                return new Promise<SesSendOutcome>((resolve) => (answer = resolve))
            },
        }
    }

    const rowOf = async (messageId: string): Promise<DeliveryRow | undefined> => {
        const result = await pool.query<DeliveryRow>(
            `SELECT state, unknown_by, failed_reason, attempts, provider_message_id, job_id, settled_at::text AS settled_at
             FROM cyclotron_email_deliveries WHERE message_id = $1`,
            [messageId]
        )
        return result.rows[0]
    }

    const countOf = async (labels: Record<string, string>): Promise<number> => {
        const metric = await register.getSingleMetric('cdp_email_deliveries_total')?.get()
        return (
            metric?.values
                .filter((value) => Object.entries(labels).every(([name, label]) => value.labels[name] === label))
                .reduce((sum, value) => sum + value.value, 0) ?? 0
        )
    }

    const deliveredOnce = async (
        messageId: string,
        outcome: SesSendOutcome,
        mode: DeliveryMode = 'enforce'
    ): Promise<DeliveryResult> => delivery(mode).deliverOnce(await attemptFor(messageId), provider(outcome).call)

    const holdRowLock = async (messageId: string): Promise<PoolClient> => {
        const holder = await pool.connect()
        await holder.query('BEGIN')
        await holder.query('SELECT 1 FROM cyclotron_email_deliveries WHERE message_id = $1 FOR UPDATE', [messageId])
        return holder
    }

    const releaseRowLock = async (holder: PoolClient): Promise<void> => {
        await holder.query('ROLLBACK')
        holder.release()
    }

    const instrumentedPool = (faults: Record<number, 'refuse' | 'lose_reply'> = {}, holdFrom = Infinity) => {
        let holdAt = holdFrom
        const instrumented = new Pool({ connectionString: SCHEMA_URL })
        const connect = instrumented.connect.bind(instrumented) as () => Promise<PoolClient>
        let open: () => void = () => {}
        let hold: () => void = () => {}
        const gate = new Promise<void>((resolve) => (open = resolve))
        const held = new Promise<void>((resolve) => (hold = resolve))
        const stats = { requested: 0 }
        Object.assign(instrumented, {
            connect: async (): Promise<PoolClient> => {
                const checkout = ++stats.requested
                if (checkout >= holdAt) {
                    hold()
                    await gate
                }
                if (faults[checkout] === 'refuse') {
                    throw new Error('connection refused')
                }
                const client = await connect()
                if (faults[checkout] === 'lose_reply') {
                    const query = client.query.bind(client) as (...args: unknown[]) => Promise<unknown>
                    client.query = (async (...args: unknown[]) => {
                        await query(...args)
                        throw new Error('connection lost')
                    }) as typeof client.query
                }
                return client
            },
        })
        const holdNextCheckouts = (): void => {
            holdAt = stats.requested + 1
        }
        return { pool: instrumented, stats, held, open, holdNextCheckouts }
    }

    const microtasksSettled = (): Promise<void> => new Promise((resolve) => setImmediate(resolve))

    describe('a first attempt settles the row from the provider outcome', () => {
        it.each([
            ['accepted', ACCEPTED, { state: 'sent', provider_message_id: 'ses-message-1', failed_reason: null }],
            ['throttled', THROTTLED, { state: 'not_sent', provider_message_id: null, failed_reason: null }],
            ['before connect', BEFORE_CONNECT, { state: 'not_sent', provider_message_id: null, failed_reason: null }],
            ['refused', REFUSED, { state: 'failed', provider_message_id: null, failed_reason: 'MessageRejected' }],
            ['unknown', UNKNOWN, { state: 'unknown', provider_message_id: null, failed_reason: null }],
        ])('%s', async (_name, outcome, expectedRow) => {
            const messageId = uuidv7()
            const ses = provider(outcome)

            const result = await delivery('enforce').deliverOnce(await attemptFor(messageId), ses.call)

            expect(result).toEqual({ kind: 'attempted', outcome })
            expect(ses.sent).toHaveLength(1)
            expect(await rowOf(messageId)).toMatchObject({ ...expectedRow, attempts: 1, unknown_by: null })
        })
    })

    describe('a later attempt reads a settled row and does not send', () => {
        it.each<[string, SesSendOutcome, DeliveryResult]>([
            ['sent', ACCEPTED, { kind: 'already_sent', providerMessageId: 'ses-message-1' }],
            ['failed', REFUSED, { kind: 'already_settled', state: 'failed', reason: 'MessageRejected' }],
            ['unknown', UNKNOWN, { kind: 'already_settled', state: 'unknown' }],
        ])('%s', async (_name, firstOutcome, expected) => {
            const messageId = uuidv7()
            await deliveredOnce(messageId, firstOutcome)
            const ses = provider(ACCEPTED)

            const result = await delivery('enforce').deliverOnce(await attemptFor(messageId), ses.call)

            expect(result).toEqual(expected)
            expect(ses.sent).toHaveLength(0)
        })
    })

    it('takes over a not_sent row with a new attempt and sends it', async () => {
        const messageId = uuidv7()
        await deliveredOnce(messageId, THROTTLED)
        const ses = provider(ACCEPTED)
        const attempt = await attemptFor(messageId)

        const result = await delivery('enforce').deliverOnce(attempt, ses.call)

        expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
        expect(ses.sent).toHaveLength(1)
        expect(await rowOf(messageId)).toMatchObject({ state: 'sent', attempts: 2, job_id: attempt.jobId })
    })

    it('waits for an attempt still in flight on another worker until its deadline passes', async () => {
        const messageId = uuidv7()
        const first = heldProvider()
        const firstAttempt = await attemptFor(messageId)
        const firstCall = delivery('enforce').deliverOnce(firstAttempt, first.call)
        await Promise.race([first.started, firstCall])
        const ses = provider(ACCEPTED)

        const second = await delivery('enforce', { observerMarginMs: 5_000 }).deliverOnce(
            await attemptFor(messageId),
            ses.call
        )

        expect(second).toMatchObject({ kind: 'not_attempted', reason: 'in_flight' })
        const retryAt = (second as { retryAt: Date }).retryAt.getTime()
        expect(retryAt).toBe(firstAttempt.callDeadlineAt.getTime() + 5_000)
        expect(ses.sent).toHaveLength(0)
        first.answer(ACCEPTED)
        await firstCall
        expect(await rowOf(messageId)).toMatchObject({ state: 'sent' })
    })

    it('writes unknown for an attempt past its deadline and never sends it again', async () => {
        const messageId = uuidv7()
        await abandonedAttempt(messageId, new Date(Date.now() - 1_000))
        const ses = provider(ACCEPTED)
        const stopsBefore = await countOf({ mode: 'enforce', would: 'stop' })
        const observerStopsBefore = await countOf({ mode: 'enforce', would: 'stop', result: 'observer_unknown' })

        const result = await delivery('enforce').deliverOnce(await attemptFor(messageId), ses.call)

        expect(result).toEqual({ kind: 'already_settled', state: 'unknown', byObserver: true })
        expect(ses.sent).toHaveLength(0)
        expect(await rowOf(messageId)).toMatchObject({ state: 'unknown', unknown_by: 'observer' })
        expect(await countOf({ mode: 'enforce', would: 'stop' })).toBe(stopsBefore + 1)
        expect(await countOf({ mode: 'enforce', would: 'stop', result: 'observer_unknown' })).toBe(
            observerStopsBefore + 1
        )
    })

    describe("a late settle by the owner's token after an observer wrote unknown", () => {
        it.each([
            ['sent', ACCEPTED, 'sent', 'sent'],
            ['failed', REFUSED, 'failed', 'failed'],
            ['not_sent is ignored', THROTTLED, 'unknown', 'settle_missed'],
            ['unknown keeps the observer as its writer and its settle time', UNKNOWN, 'unknown', 'unknown'],
        ])('%s', async (_name, lateOutcome, expectedState, countedAs) => {
            const messageId = uuidv7()
            const ownerSes = heldProvider()
            const owner = delivery('enforce').deliverOnce(
                await attemptFor(messageId, { callDeadlineAt: new Date(Date.now() - 1_000) }),
                ownerSes.call
            )
            await Promise.race([ownerSes.started, owner])
            await delivery('enforce').deliverOnce(await attemptFor(messageId), provider(ACCEPTED).call)
            const countedBefore = await countOf({ mode: 'enforce', would: 'send', result: countedAs })
            const observerSettledAt = (await rowOf(messageId))?.settled_at

            ownerSes.answer(lateOutcome)
            await owner

            const row = await rowOf(messageId)
            expect(row).toMatchObject({
                state: expectedState,
                unknown_by: expectedState === 'unknown' ? 'observer' : null,
            })
            expect(row?.settled_at === observerSettledAt).toBe(expectedState === 'unknown')
            expect(await countOf({ mode: 'enforce', would: 'send', result: countedAs })).toBe(countedBefore + 1)
        })
    })

    describe('a worker that no longer holds its job opens no attempt', () => {
        it.each<[string, (jobId: string) => Promise<unknown>]>([
            [
                'another lock',
                (jobId) => pool.query(`UPDATE cyclotron_jobs SET lock_id = $2 WHERE id = $1`, [jobId, uuidv7()]),
            ],
            [
                'released',
                (jobId) =>
                    pool.query(`UPDATE cyclotron_jobs SET status = 'available', lock_id = NULL WHERE id = $1`, [jobId]),
            ],
            [
                'cancel requested',
                (jobId) => pool.query(`UPDATE cyclotron_jobs SET cancel_requested_at = NOW() WHERE id = $1`, [jobId]),
            ],
            ['deleted', (jobId) => pool.query(`DELETE FROM cyclotron_jobs WHERE id = $1`, [jobId])],
        ])('%s', async (_name, loseJob) => {
            const messageId = uuidv7()
            const attempt = await attemptFor(messageId)
            await loseJob(attempt.jobId)
            const ses = provider(ACCEPTED)

            const result = await delivery('enforce').deliverOnce(attempt, ses.call)

            expect(result).toEqual({ kind: 'not_attempted', reason: 'job_lost' })
            expect(ses.sent).toHaveLength(0)
            expect(await rowOf(messageId)).toBeUndefined()
        })
    })

    const expire = (messageId: string) =>
        pool.query(
            `UPDATE cyclotron_email_deliveries SET expires_at = NOW() - interval '1 second' WHERE message_id = $1`,
            [messageId]
        )

    describe('a row past its expiry', () => {
        it('is taken over by another job as if it were absent, from a fresh record', async () => {
            const messageId = uuidv7()
            await deliveredOnce(messageId, ACCEPTED)
            await expire(messageId)
            const ses = provider(REFUSED)

            const result = await delivery('enforce').deliverOnce(await attemptFor(messageId), ses.call)

            expect(result).toEqual({ kind: 'attempted', outcome: REFUSED })
            expect(ses.sent).toHaveLength(1)
            expect(await rowOf(messageId)).toMatchObject({ state: 'failed', attempts: 1, provider_message_id: null })
        })
    })

    describe('a row of the same message id', () => {
        it.each<[string, { expired: boolean; newJob: boolean }, DeliveryResult, number]>([
            [
                'stops a new job with that id while the row lives, as a replay of the same send',
                { expired: false, newJob: true },
                { kind: 'already_sent', providerMessageId: 'ses-message-1' },
                0,
            ],
            [
                'is taken over by the job that wrote it, recovered under a new lock, once the row expires',
                { expired: true, newJob: false },
                { kind: 'attempted', outcome: ACCEPTED },
                1,
            ],
            [
                'is taken over by a new job with that id once the row expires',
                { expired: true, newJob: true },
                { kind: 'attempted', outcome: ACCEPTED },
                1,
            ],
        ])('%s', async (_name, { expired, newJob }, expected, sends) => {
            const messageId = uuidv7()
            const attempt = await attemptFor(messageId)
            await delivery('enforce').deliverOnce(attempt, provider(ACCEPTED).call)
            if (expired) {
                await expire(messageId)
            }
            const nextLock = uuidv7()
            if (newJob) {
                await pool.query(`DELETE FROM cyclotron_jobs WHERE id = $1`, [attempt.jobId])
                await pool.query(
                    `INSERT INTO cyclotron_jobs (id, team_id, queue_name, status, priority, scheduled, created, last_transition, lock_id)
                     VALUES ($1, $2, 'email', 'running', 0, NOW(), NOW(), NOW(), $3)`,
                    [attempt.jobId, TEAM_ID, nextLock]
                )
            } else {
                await pool.query(`UPDATE cyclotron_jobs SET lock_id = $2 WHERE id = $1`, [attempt.jobId, nextLock])
            }
            const ses = provider(ACCEPTED)

            const result = await delivery('enforce').deliverOnce({ ...attempt, lockId: nextLock }, ses.call)

            expect(result).toEqual(expected)
            expect(ses.sent).toHaveLength(sends)
        })
    })

    it('takes the row over when its owner settles not_sent while this worker reads it', async () => {
        const messageId = uuidv7()
        const ownerSes = heldProvider()
        const owner = delivery('enforce').deliverOnce(await attemptFor(messageId), ownerSes.call)
        await Promise.race([ownerSes.started, owner])
        const readHeld = instrumentedPool({}, 2)
        const ses = provider(ACCEPTED)

        try {
            const replacement = delivery('enforce', { pool: readHeld.pool }).deliverOnce(
                await attemptFor(messageId),
                ses.call
            )
            await readHeld.held
            ownerSes.answer(THROTTLED)
            await owner
            readHeld.open()

            expect(await replacement).toEqual({ kind: 'attempted', outcome: ACCEPTED })
        } finally {
            await readHeld.pool.end()
        }
        expect(ses.sent).toHaveLength(1)
        expect(await rowOf(messageId)).toMatchObject({ state: 'sent', attempts: 2 })
    })

    it('expires a row with its run key, but never before its call deadline and observer margin', async () => {
        const messageId = uuidv7()
        const attempt = await attemptFor(messageId)
        const keyExpiresAt = new Date(Date.now() + 3 * 24 * 3_600_000)
        await pool.query(
            `INSERT INTO cyclotron_idempotency_keys (id, team_id, fingerprint, expires_at) VALUES ($1, $2, 'f', $3)`,
            [attempt.jobId, TEAM_ID, keyExpiresAt]
        )

        await delivery('enforce').deliverOnce(attempt, provider(ACCEPTED).call)
        const keyed = await pool.query(`SELECT expires_at FROM cyclotron_email_deliveries WHERE message_id = $1`, [
            messageId,
        ])
        const unkeyedId = uuidv7()
        await deliveredOnce(unkeyedId, ACCEPTED)
        const unkeyed = await pool.query(
            `SELECT expires_at = attempt_started_at + interval '8 days' AS eight_days
               FROM cyclotron_email_deliveries WHERE message_id = $1`,
            [unkeyedId]
        )
        const lateId = uuidv7()
        const late = await attemptFor(lateId)
        await pool.query(
            `INSERT INTO cyclotron_idempotency_keys (id, team_id, fingerprint, expires_at) VALUES ($1, $2, 'f', NOW())`,
            [late.jobId, TEAM_ID]
        )
        await delivery('enforce', { observerMarginMs: 5_000 }).deliverOnce(late, provider(ACCEPTED).call)
        const lateRow = await pool.query(`SELECT expires_at FROM cyclotron_email_deliveries WHERE message_id = $1`, [
            lateId,
        ])

        expect(new Date(keyed.rows[0].expires_at).getTime()).toBe(keyExpiresAt.getTime())
        expect(unkeyed.rows[0].eight_days).toBe(true)
        expect(new Date(lateRow.rows[0].expires_at).getTime()).toBe(late.callDeadlineAt.getTime() + 5_000)
    })

    describe('a settle that fails twice', () => {
        const settleRefusedTwice = async (messageId: string, outcome: SesSendOutcome) => {
            const settlesRefused = instrumentedPool({ 2: 'refuse', 3: 'refuse' })
            try {
                return await delivery('enforce', { pool: settlesRefused.pool }).deliverOnce(
                    await attemptFor(messageId),
                    provider(outcome).call
                )
            } finally {
                await settlesRefused.pool.end()
            }
        }

        it('leaves an accepted send attempt_started, so a later attempt waits and never sends it again', async () => {
            const messageId = uuidv7()

            const result = await settleRefusedTwice(messageId, ACCEPTED)

            expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(await rowOf(messageId)).toMatchObject({ state: 'attempt_started' })
        })

        it('hands a not_sent attempt its carry, and the next attempt takes the row over and sends', async () => {
            const messageId = uuidv7()

            const result = await settleRefusedTwice(messageId, THROTTLED)
            expect(result).toMatchObject({ kind: 'attempted', outcome: THROTTLED })
            const ses = provider(ACCEPTED)
            const next = await delivery('enforce', { observerMarginMs: 60_000 }).deliverOnce(
                await attemptFor(messageId, { carry: (result as { carry: MessageDeliveryAttempt['carry'] }).carry }),
                ses.call
            )

            expect(next).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(ses.sent).toHaveLength(1)
            expect(await rowOf(messageId)).toMatchObject({ state: 'sent', attempts: 2 })
        })
    })

    it.each<[DeliveryMode, 'refuse' | 'lose_reply', string, string, string]>([
        ['shadow', 'refuse', 'leaves the row attempt_started', 'attempt_started', 'settle_failed'],
        ['enforce', 'refuse', 'retries it and settles the row sent', 'sent', 'sent'],
        ['enforce', 'lose_reply', 'finds its own settle on the retry and counts it sent', 'sent', 'sent'],
    ])('in %s mode, a first settle that fails with %s %s', async (mode, fault, _outcome, expectedState, label) => {
        const messageId = uuidv7()
        const firstSettleFails = instrumentedPool({ 2: fault })
        const counted = await countOf({ mode, result: label })

        try {
            const result = await delivery(mode, { pool: firstSettleFails.pool }).deliverOnce(
                await attemptFor(messageId),
                provider(ACCEPTED).call
            )
            expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
        } finally {
            await firstSettleFails.pool.end()
        }
        expect(await rowOf(messageId)).toMatchObject({ state: expectedState })
        expect(await countOf({ mode, result: label })).toBe(counted + 1)
    })

    describe('a claim that cannot be written', () => {
        it('reschedules without sending, then gives up after the retry budget', async () => {
            const messageId = uuidv7()
            const claimsRefused = instrumentedPool({ 1: 'refuse', 2: 'refuse', 3: 'refuse' })
            const ses = provider(ACCEPTED)
            const refusingClaims = delivery('enforce', { pool: claimsRefused.pool })
            const attempt = await attemptFor(messageId)
            const before = Date.now()

            try {
                const first = await refusingClaims.deliverOnce(attempt, ses.call)
                expect(first).toMatchObject({ kind: 'not_attempted', reason: 'claim_failed' })
                expect((first as { retryAt: Date }).retryAt.getTime()).toBeGreaterThanOrEqual(before + 1_000)

                const second = await refusingClaims.deliverOnce(
                    { ...attempt, carry: (first as { carry: MessageDeliveryAttempt['carry'] }).carry },
                    ses.call
                )
                expect(second).toMatchObject({ kind: 'not_attempted', reason: 'claim_failed' })

                const last = await refusingClaims.deliverOnce(
                    { ...attempt, carry: (second as { carry: MessageDeliveryAttempt['carry'] }).carry },
                    ses.call
                )
                expect(last).toEqual({ kind: 'not_attempted', reason: 'retries_exhausted' })
            } finally {
                await claimsRefused.pool.end()
            }
            expect(ses.sent).toHaveLength(0)
        })
    })

    describe('a row that cannot be read after a lost claim', () => {
        it.each<[DeliveryMode, Partial<DeliveryResult>, number]>([
            ['enforce', { kind: 'not_attempted', reason: 'claim_failed' }, 0],
            ['shadow', { kind: 'attempted', outcome: ACCEPTED }, 1],
        ])('in %s mode is treated like a claim that cannot be written', async (mode, expected, sends) => {
            const messageId = uuidv7()
            await deliveredOnce(messageId, ACCEPTED)
            const readRefused = instrumentedPool({ 2: 'refuse' })
            const ses = provider(ACCEPTED)

            try {
                const result = await delivery(mode, { pool: readRefused.pool }).deliverOnce(
                    await attemptFor(messageId),
                    ses.call
                )
                expect(result).toMatchObject(expected)
                expect(readRefused.stats.requested).toBe(2)
            } finally {
                await readRefused.pool.end()
            }
            expect(ses.sent).toHaveLength(sends)
        })
    })

    it('sends a message once when two workers attempt it at the same time', async () => {
        const messageId = uuidv7()
        const ses = provider(ACCEPTED)
        const attempts = await Promise.all([attemptFor(messageId), attemptFor(messageId)])

        const results = await Promise.all(
            attempts.map((attempt) => delivery('enforce', { observerMarginMs: 60_000 }).deliverOnce(attempt, ses.call))
        )

        expect(ses.sent).toHaveLength(1)
        const kinds = results.map((result) => result.kind)
        expect(kinds.filter((kind) => kind === 'attempted')).toHaveLength(1)
        expect(kinds.filter((kind) => kind !== 'attempted')).toEqual([
            expect.stringMatching(/^(already_sent|not_attempted)$/),
        ])
    })

    describe('never asks the pool for more connections than its caps', () => {
        it('for settles', async () => {
            const capped = instrumentedPool()
            const cappedDelivery = delivery('enforce', { pool: capped.pool, maxConcurrentSettles: 1 })
            const providers = [heldProvider(), heldProvider(), heldProvider()]
            const attempts = await Promise.all(providers.map(() => attemptFor(uuidv7())))

            try {
                const sends = providers.map((ses, index) => cappedDelivery.deliverOnce(attempts[index], ses.call))
                await Promise.all(providers.map((ses) => ses.started))
                const checkoutsBeforeSettles = capped.stats.requested
                capped.holdNextCheckouts()
                providers.forEach((ses) => ses.answer(ACCEPTED))
                await capped.held
                await microtasksSettled()

                expect(capped.stats.requested - checkoutsBeforeSettles).toBe(1)
                capped.open()
                expect(await Promise.all(sends)).toEqual(
                    providers.map(() => ({ kind: 'attempted', outcome: ACCEPTED }))
                )
            } finally {
                await capped.pool.end()
            }
            for (const attempt of attempts) {
                expect(await rowOf(attempt.messageId)).toMatchObject({ state: 'sent' })
            }
        })

        it('for a checkout that arrives after its deadline', async () => {
            const capped = instrumentedPool({}, 1)
            const cappedDelivery = delivery('enforce', { pool: capped.pool, maxConcurrentStatements: 1 })
            const ses = provider(ACCEPTED)

            try {
                const first = await cappedDelivery.deliverOnce(
                    await attemptFor(uuidv7(), { claimTimeoutMs: 50 }),
                    ses.call
                )
                const second = await cappedDelivery.deliverOnce(
                    await attemptFor(uuidv7(), { claimTimeoutMs: 50 }),
                    ses.call
                )

                expect([first, second]).toMatchObject([{ reason: 'claim_failed' }, { reason: 'claim_failed' }])
                expect(capped.stats.requested).toBe(1)

                capped.open()
                const third = await cappedDelivery.deliverOnce(await attemptFor(uuidv7()), ses.call)

                expect(third).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            } finally {
                capped.open()
                await capped.pool.end()
            }
            expect(ses.sent).toHaveLength(1)
        })

        it('for reads', async () => {
            const owners = [heldProvider(), heldProvider(), heldProvider()]
            const messageIds = owners.map(() => uuidv7())
            const ownerSends = await Promise.all(
                owners.map(async (ses, index) => {
                    const send = delivery('enforce').deliverOnce(await attemptFor(messageIds[index]), ses.call)
                    await ses.started
                    return { send }
                })
            )
            const capped = instrumentedPool({}, 4)
            const cappedDelivery = delivery('enforce', {
                pool: capped.pool,
                maxConcurrentStatements: 1,
                observerMarginMs: 60_000,
            })
            const ses = provider(ACCEPTED)

            try {
                const replacements = await Promise.all(messageIds.map((messageId) => attemptFor(messageId)))
                const reads = replacements.map((attempt) => cappedDelivery.deliverOnce(attempt, ses.call))
                await capped.held
                await microtasksSettled()

                expect(capped.stats.requested).toBe(4)
                capped.open()
                for (const read of await Promise.all(reads)) {
                    expect(read).toMatchObject({ kind: 'not_attempted', reason: 'in_flight' })
                }
            } finally {
                await capped.pool.end()
                owners.forEach((owner) => owner.answer(ACCEPTED))
                await Promise.all(ownerSends.map(({ send }) => send))
            }
            expect(ses.sent).toHaveLength(0)
        })
    })

    describe('in shadow mode', () => {
        it('records and settles the row like enforcement', async () => {
            const messageId = uuidv7()

            const result = await deliveredOnce(messageId, ACCEPTED, 'shadow')

            expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(await rowOf(messageId)).toMatchObject({ state: 'sent', provider_message_id: 'ses-message-1' })
        })

        it('skips its settle while the worker stops, so the acknowledgment never waits on it', async () => {
            const messageId = uuidv7()
            const skippedBefore = await countOf({ mode: 'shadow', would: 'send', result: 'settle_skipped' })
            const ses = provider(ACCEPTED)

            const result = await delivery('shadow', { stopping: () => true }).deliverOnce(
                await attemptFor(messageId),
                ses.call
            )

            expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(ses.sent).toHaveLength(1)
            expect(await rowOf(messageId)).toMatchObject({ state: 'attempt_started' })
            expect(await countOf({ mode: 'shadow', would: 'send', result: 'settle_skipped' })).toBe(skippedBefore + 1)
        })

        it('sends without a settle when its claim never reached the database', async () => {
            const claimRefused = instrumentedPool({ 1: 'refuse' })
            const ses = provider(ACCEPTED)

            try {
                const result = await delivery('shadow', { pool: claimRefused.pool }).deliverOnce(
                    await attemptFor(uuidv7()),
                    ses.call
                )
                expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
                expect(claimRefused.stats.requested).toBe(1)
            } finally {
                await claimRefused.pool.end()
            }
            expect(ses.sent).toHaveLength(1)
        })

        it('counts a send enforcement would stop and sends it anyway', async () => {
            const messageId = uuidv7()
            await deliveredOnce(messageId, ACCEPTED, 'shadow')
            const wouldStopBefore = await countOf({ mode: 'shadow', would: 'stop', result: 'already_sent' })
            const ses = provider(ACCEPTED)

            const result = await delivery('shadow').deliverOnce(await attemptFor(messageId), ses.call)

            expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(ses.sent).toHaveLength(1)
            expect(await countOf({ mode: 'shadow', would: 'stop', result: 'already_sent' })).toBe(wouldStopBefore + 1)
            expect(await rowOf(messageId)).toMatchObject({ state: 'sent', attempts: 1 })
        })

        it.each([
            ['the provider accepts it', false, 2, { state: 'sent', provider_message_id: 'ses-message-1' }],
            ['the provider call throws', true, 2, { state: 'unknown', provider_message_id: null }],
            ['its retry budget is spent', false, 0, { state: 'sent', provider_message_id: 'ses-message-1' }],
        ])(
            'settles the row by its token when the claim committed but its reply was lost, and %s',
            async (_name, throws, maxNotAttemptedRetries, expectedRow) => {
                const messageId = uuidv7()
                const claimReplyLost = instrumentedPool({ 1: 'lose_reply' })
                const ses = provider(ACCEPTED)
                const call = throws ? () => Promise.reject(new Error('socket hang up')) : ses.call

                try {
                    const result = delivery('shadow', {
                        pool: claimReplyLost.pool,
                        maxNotAttemptedRetries,
                    }).deliverOnce(await attemptFor(messageId), call)
                    await (throws
                        ? expect(result).rejects.toThrow('socket hang up')
                        : expect(result).resolves.toEqual({ kind: 'attempted', outcome: ACCEPTED }))
                } finally {
                    await claimReplyLost.pool.end()
                }
                expect(await rowOf(messageId)).toMatchObject(expectedRow)
            }
        )

        it('sends when the claim cannot be written', async () => {
            const messageId = uuidv7()
            await deliveredOnce(messageId, THROTTLED, 'shadow')
            const holder = await holdRowLock(messageId)
            const ses = provider(ACCEPTED)

            try {
                const result = await delivery('shadow').deliverOnce(
                    await attemptFor(messageId, { claimTimeoutMs: 200 }),
                    ses.call
                )
                expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            } finally {
                await releaseRowLock(holder)
            }
            expect(ses.sent).toHaveLength(1)
        })
    })

    it('neither records nor counts a team that is off', async () => {
        const messageId = uuidv7()
        const ses = provider(ACCEPTED)

        const result = await delivery('off').deliverOnce(await attemptFor(messageId), ses.call)

        expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
        expect(ses.sent).toHaveLength(1)
        expect(await rowOf(messageId)).toBeUndefined()
    })

    async function abandonedAttempt(messageId: string, callDeadlineAt: Date): Promise<void> {
        const dying = heldProvider()
        const owner = delivery('enforce').deliverOnce(await attemptFor(messageId, { callDeadlineAt }), dying.call)
        await Promise.race([dying.started, owner])
    }
})
