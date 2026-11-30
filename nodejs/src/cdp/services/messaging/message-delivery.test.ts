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
            `SELECT state, unknown_by, failed_reason, attempts, provider_message_id, job_id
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
        const firstCall = delivery('enforce').deliverOnce(await attemptFor(messageId), first.call)
        await Promise.race([first.started, firstCall])
        const ses = provider(ACCEPTED)

        const second = await delivery('enforce', { observerMarginMs: 5_000 }).deliverOnce(
            await attemptFor(messageId),
            ses.call
        )

        expect(second).toMatchObject({ kind: 'not_attempted', reason: 'in_flight' })
        const retryAt = (second as { retryAt: Date }).retryAt.getTime()
        expect(retryAt).toBeGreaterThan(Date.now() + 60_000)
        expect(ses.sent).toHaveLength(0)
        first.answer(ACCEPTED)
        await firstCall
        expect(await rowOf(messageId)).toMatchObject({ state: 'sent' })
    })

    it('writes unknown for an attempt past its deadline and never sends it again', async () => {
        const messageId = uuidv7()
        await abandonedAttempt(messageId, new Date(Date.now() - 1_000))
        const ses = provider(ACCEPTED)

        const result = await delivery('enforce').deliverOnce(await attemptFor(messageId), ses.call)

        expect(result).toEqual({ kind: 'already_settled', state: 'unknown' })
        expect(ses.sent).toHaveLength(0)
        expect(await rowOf(messageId)).toMatchObject({ state: 'unknown', unknown_by: 'observer' })
    })

    describe("a late settle by the owner's token after an observer wrote unknown", () => {
        it.each([
            ['sent', ACCEPTED, 'sent'],
            ['failed', REFUSED, 'failed'],
            ['not_sent is ignored', THROTTLED, 'unknown'],
        ])('%s', async (_name, lateOutcome, expectedState) => {
            const messageId = uuidv7()
            const ownerSes = heldProvider()
            const owner = delivery('enforce').deliverOnce(
                await attemptFor(messageId, { callDeadlineAt: new Date(Date.now() - 1_000) }),
                ownerSes.call
            )
            await Promise.race([ownerSes.started, owner])
            await delivery('enforce').deliverOnce(await attemptFor(messageId), provider(ACCEPTED).call)

            ownerSes.answer(lateOutcome)
            await owner

            expect(await rowOf(messageId)).toMatchObject({ state: expectedState })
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

    it('claims a row past its expiry as if it were absent', async () => {
        const messageId = uuidv7()
        await deliveredOnce(messageId, ACCEPTED)
        await pool.query(
            `UPDATE cyclotron_email_deliveries SET expires_at = NOW() - interval '1 second' WHERE message_id = $1`,
            [messageId]
        )
        const ses = provider(ACCEPTED)

        const result = await delivery('enforce').deliverOnce(await attemptFor(messageId), ses.call)

        expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
        expect(ses.sent).toHaveLength(1)
    })

    it('expires a row with its run key, renewed on every claim', async () => {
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
        const unkeyed = await pool.query(`SELECT expires_at FROM cyclotron_email_deliveries WHERE message_id = $1`, [
            unkeyedId,
        ])

        expect(new Date(keyed.rows[0].expires_at).getTime()).toBe(keyExpiresAt.getTime())
        const eightDays = 8 * 24 * 3_600_000
        expect(new Date(unkeyed.rows[0].expires_at).getTime()).toBeGreaterThan(Date.now() + eightDays - 60_000)
    })

    describe('a settle that fails twice', () => {
        const settleBlockedBy = async (messageId: string, outcome: SesSendOutcome) => {
            let holder: PoolClient | undefined
            const result = await delivery('enforce', { settleTimeoutMs: 200 }).deliverOnce(
                await attemptFor(messageId),
                async () => {
                    holder = await holdRowLock(messageId)
                    return outcome
                }
            )
            const rowWhileBlocked = await rowOf(messageId)
            await releaseRowLock(holder!)
            return { result, rowWhileBlocked }
        }

        it('leaves an accepted send attempt_started, so a later attempt waits and never sends it again', async () => {
            const messageId = uuidv7()

            const { result, rowWhileBlocked } = await settleBlockedBy(messageId, ACCEPTED)

            expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(rowWhileBlocked).toMatchObject({ state: 'attempt_started' })
        })

        it('hands a not_sent attempt its token, and the next attempt takes the row over and sends', async () => {
            const messageId = uuidv7()

            const { result } = await settleBlockedBy(messageId, THROTTLED)
            expect(result).toMatchObject({
                kind: 'attempted',
                outcome: THROTTLED,
                carry: { unsentTokens: [expect.any(String)] },
            })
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

    describe('a claim that cannot be written', () => {
        it('reschedules without sending, then gives up after the retry budget', async () => {
            const messageId = uuidv7()
            await deliveredOnce(messageId, THROTTLED)
            const holder = await holdRowLock(messageId)
            const ses = provider(ACCEPTED)
            const slowClaims = delivery('enforce')

            try {
                const first = await slowClaims.deliverOnce(
                    await attemptFor(messageId, { claimTimeoutMs: 200 }),
                    ses.call
                )
                expect(first).toMatchObject({
                    kind: 'not_attempted',
                    reason: 'claim_failed',
                    carry: { notAttemptedRetries: 1 },
                })
                expect((first as { retryAt: Date }).retryAt.getTime()).toBeGreaterThan(Date.now())

                const last = await slowClaims.deliverOnce(
                    await attemptFor(messageId, { claimTimeoutMs: 200, carry: { notAttemptedRetries: 2 } }),
                    ses.call
                )
                expect(last).toEqual({ kind: 'not_attempted', reason: 'retries_exhausted' })
            } finally {
                await releaseRowLock(holder)
            }
            expect(ses.sent).toHaveLength(0)
        })
    })

    describe('a row that cannot be read after a lost claim', () => {
        const poolWhoseReadsFail = (): Pool => {
            const failing = new Pool({ connectionString: SCHEMA_URL })
            failing.on('connect', (client) => {
                const query = client.query.bind(client) as (...args: unknown[]) => unknown
                client.query = ((config: string | { text: string }, ...rest: unknown[]) =>
                    (typeof config === 'string' ? config : config.text).trimStart().startsWith('SELECT')
                        ? Promise.reject(new Error('read failed'))
                        : query(config, ...rest)) as typeof client.query
            })
            return failing
        }

        it.each<[DeliveryMode, Partial<DeliveryResult>, number]>([
            ['enforce', { kind: 'not_attempted', reason: 'claim_failed' }, 0],
            ['shadow', { kind: 'attempted', outcome: ACCEPTED }, 1],
        ])('in %s mode is treated like a claim that cannot be written', async (mode, expected, sends) => {
            const messageId = uuidv7()
            await deliveredOnce(messageId, ACCEPTED)
            const failingPool = poolWhoseReadsFail()
            const ses = provider(ACCEPTED)

            try {
                const result = await delivery(mode, { pool: failingPool }).deliverOnce(
                    await attemptFor(messageId),
                    ses.call
                )
                expect(result).toMatchObject(expected)
            } finally {
                await failingPool.end()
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

    describe('in shadow mode', () => {
        it('records and settles the row like enforcement', async () => {
            const messageId = uuidv7()

            const result = await deliveredOnce(messageId, ACCEPTED, 'shadow')

            expect(result).toEqual({ kind: 'attempted', outcome: ACCEPTED })
            expect(await rowOf(messageId)).toMatchObject({ state: 'sent', provider_message_id: 'ses-message-1' })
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
