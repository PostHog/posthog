import { randomUUID } from 'crypto'
import { register } from 'prom-client'

import { deleteKeysWithPrefix } from '~/common/redis/_tests/redis'
import { RedisV2, createRedisV2PoolFromConfig } from '~/common/redis/redis-v2'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { waitForExpect } from '~/tests/helpers/expectations'
import { Hub } from '~/types'

import { RateLimiterService } from './rate-limiter.service'

const KEY = `@posthog-test/ses-rate-limiter/${randomUUID()}/bucket`

describe('RateLimiterService', () => {
    jest.retryTimes(3, { logErrorsBeforeRetry: true })

    let hub: Hub
    let redis: RedisV2
    let limiter: RateLimiterService

    beforeEach(async () => {
        hub = await createHub()
        // Reuse the local CDP Redis for tests — same wire protocol, same atomicity.
        // In production this points at the dedicated SES rate-limiter Valkey.
        redis = createRedisV2PoolFromConfig({
            connection: hub.CDP_REDIS_HOST
                ? {
                      url: hub.CDP_REDIS_HOST,
                      options: { port: hub.CDP_REDIS_PORT, password: hub.CDP_REDIS_PASSWORD },
                  }
                : { url: hub.REDIS_URL },
            poolMinSize: hub.REDIS_POOL_MIN_SIZE,
            poolMaxSize: hub.REDIS_POOL_MAX_SIZE,
        })
        limiter = new RateLimiterService(redis, { name: 'ses-rate-limiter' })
        await deleteKeysWithPrefix(redis, KEY)
    })

    afterEach(async () => {
        await closeHub(hub)
    })

    it('cold-starts at full capacity', async () => {
        const granted = await limiter.claimUpTo({
            key: KEY,
            requested: 50,
            capacity: 50,
            refillPerSecond: 100,
        })
        expect(granted).toBe(50)
    })

    it('returns 0 when the bucket is drained', async () => {
        await limiter.claimUpTo({ key: KEY, requested: 50, capacity: 50, refillPerSecond: 100 })
        // Second claim immediately after — refill in 0ms is negligible, ~0 tokens available
        const granted = await limiter.claimUpTo({
            key: KEY,
            requested: 50,
            capacity: 50,
            refillPerSecond: 100,
        })
        expect(granted).toBeLessThan(5)
    })

    it('grants partial when fewer tokens are available than requested', async () => {
        // First, drain 40 of 50.
        await limiter.claimUpTo({ key: KEY, requested: 40, capacity: 50, refillPerSecond: 0 })
        // refillPerSecond=0 keeps the residual at exactly 10 tokens.
        const granted = await limiter.claimUpTo({
            key: KEY,
            requested: 50,
            capacity: 50,
            refillPerSecond: 0,
        })
        expect(granted).toBe(10)
    })

    it('refills tokens over time', async () => {
        await limiter.claimUpTo({ key: KEY, requested: 50, capacity: 50, refillPerSecond: 100 })
        // Wait 200ms — at 100 tokens/sec, ~20 tokens should refill.
        await new Promise((resolve) => setTimeout(resolve, 200))
        const granted = await limiter.claimUpTo({
            key: KEY,
            requested: 50,
            capacity: 50,
            refillPerSecond: 100,
        })
        // Allow a wide margin — real-time-based, can vary on busy CI.
        expect(granted).toBeGreaterThanOrEqual(10)
        expect(granted).toBeLessThanOrEqual(30)
    })

    it('atomically serializes concurrent claims so the sum never exceeds capacity', async () => {
        // Two pods racing for the same bucket. Single Lua script per call → Valkey
        // serializes them, so the sum-of-grants is bounded by the bucket capacity.
        const N = 5
        const claims = await Promise.all(
            Array.from({ length: N }, () =>
                limiter.claimUpTo({ key: KEY, requested: 50, capacity: 50, refillPerSecond: 0 })
            )
        )
        const total = claims.reduce((a, b) => a + b, 0)
        expect(total).toBe(50)
        // Exactly one caller got the full bucket; the rest got 0.
        expect(claims.filter((c) => c > 0)).toHaveLength(1)
    })

    it('caps tokens at capacity even after long idle', async () => {
        await limiter.claimUpTo({ key: KEY, requested: 50, capacity: 50, refillPerSecond: 1000 })
        // Wait long enough that uncapped accrual would exceed capacity.
        await new Promise((resolve) => setTimeout(resolve, 100))
        const granted = await limiter.claimUpTo({
            key: KEY,
            requested: 1000,
            capacity: 50,
            refillPerSecond: 1000,
        })
        expect(granted).toBe(50)
    })

    describe('metric emission', () => {
        // Counters are module-scoped globals — use deltas (after − before) per
        // test so we don't have to reset shared state between runs.
        const readCounter = async (labels: Record<string, string>): Promise<number> => {
            const metric = register.getSingleMetric('cdp_rate_limiter_claim_total')
            if (!metric) {
                return 0
            }
            const data = await metric.get()
            return data.values
                .filter((v: any) =>
                    Object.entries(labels).every(([k, val]) => (v.labels as Record<string, string>)[k] === val)
                )
                .reduce((sum: number, v: any) => sum + v.value, 0)
        }

        it('increments granted_full when the grant equals the request', async () => {
            const labels = { limiter: 'ses-rate-limiter', result: 'granted_full' }
            const before = await readCounter(labels)

            const granted = await limiter.claimUpTo({ key: KEY, requested: 5, capacity: 10, refillPerSecond: 0 })
            expect(granted).toBe(5)

            const after = await readCounter(labels)
            expect(after - before).toBe(1)
        })

        it('increments granted_partial when the grant is less than the request', async () => {
            // Drain to 2 tokens, then ask for 5.
            await limiter.claimUpTo({ key: KEY, requested: 8, capacity: 10, refillPerSecond: 0 })

            const labels = { limiter: 'ses-rate-limiter', result: 'granted_partial' }
            const before = await readCounter(labels)

            const granted = await limiter.claimUpTo({ key: KEY, requested: 5, capacity: 10, refillPerSecond: 0 })
            expect(granted).toBe(2)

            const after = await readCounter(labels)
            expect(after - before).toBe(1)
        })

        it('increments denied when the bucket is empty', async () => {
            // Drain the bucket fully.
            await limiter.claimUpTo({ key: KEY, requested: 10, capacity: 10, refillPerSecond: 0 })

            const labels = { limiter: 'ses-rate-limiter', result: 'denied' }
            const before = await readCounter(labels)

            const granted = await limiter.claimUpTo({ key: KEY, requested: 5, capacity: 10, refillPerSecond: 0 })
            expect(granted).toBe(0)

            const after = await readCounter(labels)
            expect(after - before).toBe(1)
        })

        it('increments valkey_error when the Lua call throws', async () => {
            // Synthetic broken pool — useClient rejects on every call.
            const brokenValkey = {
                useClient: jest.fn().mockRejectedValue(new Error('connection lost')),
                usePipeline: jest.fn(),
            } as unknown as RedisV2
            const brokenLimiter = new RateLimiterService(brokenValkey, { name: 'broken-limiter' })

            const labels = { limiter: 'broken-limiter', result: 'valkey_error' }
            const before = await readCounter(labels)

            const granted = await brokenLimiter.claimUpTo({
                key: KEY,
                requested: 5,
                capacity: 10,
                refillPerSecond: 0,
            })
            // Fail-closed: thrown error → 0 granted.
            expect(granted).toBe(0)

            const after = await readCounter(labels)
            expect(after - before).toBe(1)
        })
    })

    describe('claimAllOrNothing', () => {
        const AON_KEY = `${KEY}/all-or-nothing`

        it('grants and charges the pool when the bucket covers the request', async () => {
            const claim = await limiter.claimAllOrNothing(
                { key: AON_KEY, requested: 30, capacity: 50, refillPerSecond: 0 },
                600_000
            )
            expect(claim).toEqual({ granted: true, retryAfterMs: null, reserved: false })
            // The remainder is all that is left to claim.
            expect(await limiter.claimUpTo({ key: AON_KEY, requested: 50, capacity: 50, refillPerSecond: 0 })).toBe(20)
        })

        it.each([
            ['a raise grants the new allowance minus what was spent', [1000], 970],
            ['a cut clamps the pool to the smaller allowance', [50], 50],
            ['switching back after a cut grants no allowance twice', [50, 100], 50],
            ['a lower capacity after a raise clamps the pool for good', [1000, 100, 1000], 100],
        ])('%s', async (_case, capacities, expectedGrant) => {
            const bucket = (capacity: number) => ({ key: AON_KEY, capacity, refillPerSecond: 0 })
            await limiter.claimAllOrNothing({ ...bucket(100), requested: 30 }, 600_000)
            for (const capacity of capacities.slice(0, -1)) {
                await limiter.claimUpTo({ ...bucket(capacity), requested: 0 })
            }
            const finalBucket = bucket(capacities[capacities.length - 1])

            expect(
                await limiter.claimAllOrNothing({ ...finalBucket, requested: expectedGrant + 1 }, 600_000)
            ).toMatchObject({
                granted: false,
            })
            expect(
                await limiter.claimAllOrNothing({ ...finalBucket, requested: expectedGrant }, 600_000)
            ).toMatchObject({
                granted: true,
            })
        })

        it('consumes nothing on denial, so retries cannot starve the bucket', async () => {
            // The bucket cannot cover the request, so the claim must leave the pool untouched.
            // Without that, a rescheduled multi-recipient send would burn the refill on every
            // retry while never sending.
            const req = { key: `${AON_KEY}/denied`, requested: 30, capacity: 10, refillPerSecond: 0 }
            const claim = await limiter.claimAllOrNothing(req, 600_000)
            // refillPerSecond 0 means the missing tokens never accrue, so no horizon is reported.
            expect(claim).toEqual({ granted: false, retryAfterMs: null, reserved: false })
            expect(await limiter.claimUpTo({ ...req, requested: 10 })).toBe(10)
        })

        it('reports on denial how long until the missing tokens accrue', async () => {
            // Cold start: the bucket holds exactly its capacity of 10, so the request for 30 is
            // missing 20 tokens. At 2 tokens/s that is 10 seconds.
            const claim = await limiter.claimAllOrNothing(
                { key: `${AON_KEY}/horizon`, requested: 30, capacity: 10, refillPerSecond: 2 },
                600_000
            )
            expect(claim).toEqual({ granted: false, retryAfterMs: 10_000, reserved: true })
        })

        it('fails closed when the Lua call throws', async () => {
            const brokenValkey = {
                useClient: jest.fn().mockRejectedValue(new Error('connection lost')),
                usePipeline: jest.fn(),
            } as unknown as RedisV2
            const brokenLimiter = new RateLimiterService(brokenValkey, { name: 'broken-limiter' })
            // A null horizon is how the caller tells an unreachable limiter from a reached cap.
            const claim = await brokenLimiter.claimAllOrNothing(
                { key: AON_KEY, requested: 5, capacity: 50, refillPerSecond: 1 },
                600_000
            )
            expect(claim).toEqual({ granted: false, retryAfterMs: null, reserved: false })
        })
    })

    describe('chargeWithDebt', () => {
        const bucket = { key: KEY, capacity: 10, refillPerSecond: 0 }

        it('charges into debt down to one bucket below empty, so a full claim waits for two buckets of refill', async () => {
            expect(await limiter.chargeWithDebt({ ...bucket, requested: 15 })).toEqual({ charged: 15, balance: -5 })
            expect(await limiter.chargeWithDebt({ ...bucket, requested: 15 })).toEqual({ charged: 5, balance: -10 })
            expect(await limiter.chargeWithDebt({ ...bucket, requested: 1 })).toEqual({ charged: 0, balance: -10 })

            const claim = await limiter.claimOrReserve({ ...bucket, refillPerSecond: 0.1, requested: 10 }, 3_600_000)

            expect(claim).toMatchObject({ granted: 0, reserved: true })
            expect(claim.retryAfterMs).toBeGreaterThan(130_000)
            expect(claim.retryAfterMs).toBeLessThanOrEqual(200_000)
        })

        it('charges nothing and keeps the debt when a charge at a larger capacity left the pool deeper', async () => {
            expect(await limiter.chargeWithDebt({ ...bucket, capacity: 20, requested: 40 })).toEqual({
                charged: 40,
                balance: -20,
            })

            expect(await limiter.chargeWithDebt({ ...bucket, requested: 5 })).toEqual({ charged: 0, balance: -20 })
        })

        it('reports a fractional debt without rounding it', async () => {
            await redis.useClient({ name: 'test-seed' }, (client) => client.hset(KEY, { ts: '0', pool: '-0.5' }))

            expect(await limiter.chargeWithDebt({ ...bucket, requested: 1 })).toEqual({ charged: 1, balance: -1.5 })
        })
    })

    describe('claimAllOrNothingAcross', () => {
        let claims = 0
        const newClaim = () => ({ key: `${KEY}/across/claim-${++claims}`, attempt: 'attempt-1', ttlSeconds: 60 })

        it.each([
            ['a fraction', 0, 1.5],
            ['an expiry past Redis range', 1, 1e16],
        ])('charges no bucket when a TTL is %s that EXPIRE rejects', async (_case, badIndex, ttlSeconds) => {
            const first = { key: `${KEY}/across/first`, requested: 1, capacity: 5, refillPerSecond: 0 }
            const second = { key: `${KEY}/across/second`, requested: 1, capacity: 5, refillPerSecond: 0 }
            const reqs = [first, second].map((req, i) => (i === badIndex ? { ...req, ttlSeconds } : req))
            const claim = await limiter.claimAllOrNothingAcross(reqs, newClaim())
            expect(claim).toBe('unavailable')
            expect(await limiter.claimUpTo({ ...first, requested: 5 })).toBe(5)
            expect(await limiter.claimUpTo({ ...second, requested: 5 })).toBe(5)
        })

        it('grants again once every exhausted bucket refills', async () => {
            const drained = [
                { key: `${KEY}/across/refill-first`, requested: 1, capacity: 1, refillPerSecond: 0 },
                { key: `${KEY}/across/refill-second`, requested: 1, capacity: 1, refillPerSecond: 0 },
            ]
            expect(await limiter.claimAllOrNothingAcross(drained, newClaim())).toBe('granted')
            expect(await limiter.claimAllOrNothingAcross(drained, newClaim())).toBe('denied')

            const refilling = drained.map((req) => ({ ...req, refillPerSecond: 50 }))
            await waitForExpect(
                async () => expect(await limiter.claimAllOrNothingAcross(refilling, newClaim())).toBe('granted'),
                2_000,
                10
            )
        })
    })

    describe('claimAllOrNothingUnreserved beside the email worker', () => {
        let key: string
        let testSends: RateLimiterService

        const answered = <T>(reply: T | null): T => {
            if (reply === null) {
                throw new Error('Valkey did not answer')
            }
            return reply
        }
        const valkeyNowMs = async (): Promise<number> =>
            answered(
                await redis.useClient({ name: 'test-time' }, async (client) => {
                    const [seconds, micros] = await client.time()
                    return Number(seconds) * 1000 + Math.floor(Number(micros) / 1000)
                })
            )
        const stored = async (): Promise<Record<string, string>> =>
            answered(await redis.useClient({ name: 'test-read' }, (client) => client.hgetall(key)))
        const seed = async (fields: {
            pool: number
            cap: number
            lcap?: number
            lrate?: number
            msAgo: number
        }): Promise<number> => {
            const ts = (await valkeyNowMs()) - fields.msAgo
            const { msAgo: _, ...rest } = fields
            await redis.useClient({ name: 'test-seed' }, (client) =>
                client.hset(key, {
                    ts: String(ts),
                    ...Object.fromEntries(Object.entries(rest).map(([field, value]) => [field, String(value)])),
                })
            )
            return ts
        }
        const workerClaims = (requested: number, { capacity = 200, refillPerSecond = 400 } = {}): Promise<number> =>
            limiter.claimUpTo({ key, requested, capacity, refillPerSecond, recordSettings: true })
        const testSendClaims = (
            requested: number,
            { capacity = 50, refillPerSecond = 100 } = {}
        ): Promise<'granted' | 'denied' | 'exceeds_capacity' | 'unavailable'> =>
            testSends.claimAllOrNothingUnreserved({ key, requested, capacity, refillPerSecond })

        beforeEach(() => {
            key = `${KEY}/unreserved/${randomUUID()}`
            testSends = new RateLimiterService(redis, { name: 'ses-test-sends' })
        })

        it('keeps the worker refill since its last claim on a drained bucket', async () => {
            await seed({ pool: 0, cap: 200, lcap: 200, lrate: 400, msAgo: 500 })

            expect(await testSendClaims(3)).toBe('granted')

            expect(await stored()).toMatchObject({ pool: '197' })
            expect(await workerClaims(200)).toBeGreaterThanOrEqual(197)
        })

        it('keeps its debit when the worker refills to capacity right after', async () => {
            const ts = await seed({ pool: 200, cap: 200, lcap: 200, lrate: 400, msAgo: 10_000 })

            expect(await testSendClaims(3)).toBe('granted')

            const { pool, ts: tsAfter } = await stored()
            expect(pool).toBe('197')
            expect(Number(tsAfter)).toBeGreaterThan(ts)
        })

        it('refills at the worker rate and keeps its debit for the next claim', async () => {
            await seed({ pool: 0, cap: 200, lcap: 200, lrate: 1, msAgo: 60_000 })

            expect(await testSendClaims(60)).toBe('granted')
            expect(await testSendClaims(10)).toBe('denied')
        })

        it('refills at its own rate before a worker claim records the worker rate', async () => {
            await seed({ pool: 0, cap: 200, msAgo: 30_000 })

            expect(await testSendClaims(40, { refillPerSecond: 1 })).toBe('denied')
            expect(await testSendClaims(30, { refillPerSecond: 1 })).toBe('granted')
        })

        it('grants more than its own capacity when the worker balance covers it', async () => {
            expect(await workerClaims(10)).toBe(10)

            expect(await testSendClaims(60)).toBe('granted')

            expect(Number((await stored()).pool)).toBeGreaterThanOrEqual(130)
        })

        it('takes nothing from the worker when it denies', async () => {
            expect(await workerClaims(150, { refillPerSecond: 0 })).toBe(150)

            expect(await testSendClaims(60)).toBe('denied')

            expect(await workerClaims(200, { refillPerSecond: 0 })).toBe(50)
        })

        it('holds no more than a cut worker capacity once the worker claims under it', async () => {
            expect(await workerClaims(1, { refillPerSecond: 0 })).toBe(1)
            expect(await workerClaims(1, { capacity: 50, refillPerSecond: 0 })).toBe(1)

            expect(await testSendClaims(51, { capacity: 200 })).toBe('exceeds_capacity')
            expect(await testSendClaims(49, { capacity: 200 })).toBe('granted')
            expect(await testSendClaims(1, { capacity: 200 })).toBe('denied')
        })

        it('keeps the worker capacity when another claimUpTo caller shares the bucket', async () => {
            expect(await workerClaims(1, { capacity: 50, refillPerSecond: 0 })).toBe(1)
            expect(await limiter.claimUpTo({ key, requested: 1, capacity: 200, refillPerSecond: 0 })).toBe(1)

            expect(await testSendClaims(51, { capacity: 200 })).toBe('exceeds_capacity')
        })

        it('never moves the bucket time back when the Valkey clock steps backward', async () => {
            const ts = await seed({ pool: 10, cap: 200, lcap: 200, lrate: 400, msAgo: -5_000 })

            expect(await testSendClaims(3)).toBe('granted')
            expect(await testSendClaims(20)).toBe('denied')

            expect(await stored()).toMatchObject({ ts: String(ts), pool: '7' })
        })

        it('keeps the bucket time through worker and test-send claims under a backward clock step, so a denied claim waits for it', async () => {
            const slow = { capacity: 10, refillPerSecond: 0.01 }
            await seed({ pool: 2, cap: 10, lcap: 10, lrate: 0.01, msAgo: -300_000 })

            expect(await workerClaims(1, slow)).toBe(1)
            expect(await testSendClaims(1, slow)).toBe('granted')
            const claim = await limiter.claimOrReserve({ key, requested: 1, ...slow }, 3_600_000)

            expect(claim).toMatchObject({ granted: 0, reserved: true })
            expect(claim.retryAfterMs).toBeGreaterThan(340_000)
        })

        it.each([
            ['no earlier slot', null],
            ['an earlier slot that expired before the step', 10_000],
        ])(
            'refills again within one full bucket of refill after a backward clock step of an hour, with %s',
            async (_case, resvBeforeTs) => {
                const slow = { capacity: 10, refillPerSecond: 0.1 }
                const ts = await seed({ pool: 1, cap: 10, lcap: 10, lrate: 0.1, msAgo: -3_600_000 })
                if (resvBeforeTs !== null) {
                    await redis.useClient({ name: 'test-seed' }, (client) =>
                        client.hset(key, { resv: String(ts - resvBeforeTs) })
                    )
                }

                expect(await limiter.claimOrReserve({ key, requested: 1, ...slow }, 3_600_000)).toMatchObject({
                    granted: 1,
                })
                const denied = await limiter.claimOrReserve({ key, requested: 1, ...slow }, 3_600_000)

                expect(denied).toMatchObject({ granted: 0, reserved: true })
                expect(denied.retryAfterMs).toBeGreaterThan(60_000)
                expect(denied.retryAfterMs).toBeLessThanOrEqual(110_000)
            }
        )

        it.each([
            ['skips a slot that expired before the step', 3_600_000, 3_590_000, 110_000, 110_000],
            ['keeps a slot still pending past the capped time', 200_000, 210_000, 150_000, 220_000],
        ])(
            'on the first denial after a backward clock step %s',
            async (_case, tsAheadMs, resvAheadMs, minRetryMs, maxRetryMs) => {
                const ts = await seed({ pool: 0, cap: 10, lcap: 10, lrate: 0.1, msAgo: -tsAheadMs })
                await redis.useClient({ name: 'test-seed' }, (client) =>
                    client.hset(key, { resv: String(ts - tsAheadMs + resvAheadMs) })
                )

                const denied = await limiter.claimOrReserve(
                    { key, requested: 1, capacity: 10, refillPerSecond: 0.1 },
                    3_600_000
                )

                expect(denied).toMatchObject({ granted: 0, reserved: true })
                expect(denied.retryAfterMs).toBeGreaterThanOrEqual(minRetryMs)
                expect(denied.retryAfterMs).toBeLessThanOrEqual(maxRetryMs)
            }
        )

        it('cold-starts at its own capacity, and the worker adds the rest of its own', async () => {
            expect(await testSendClaims(3, { refillPerSecond: 0 })).toBe('granted')

            expect(await workerClaims(200, { refillPerSecond: 0 })).toBe(197)
        })

        it('credits its own capacity raise before the worker claims', async () => {
            expect(await testSendClaims(1, { capacity: 50, refillPerSecond: 0 })).toBe('granted')
            expect(await testSendClaims(1, { capacity: 100, refillPerSecond: 0 })).toBe('granted')

            expect(await workerClaims(200, { refillPerSecond: 0 })).toBe(198)
        })

        it('refuses a cold claim above its own capacity without starting the bucket', async () => {
            expect(await testSendClaims(26, { capacity: 25 })).toBe('exceeds_capacity')

            expect(await stored()).toEqual({})
        })
    })

    describe('claimOrReserve', () => {
        const RESERVE_KEY = `${KEY}/reserve`
        const req = { key: RESERVE_KEY, requested: 1, capacity: 2, refillPerSecond: 2 }

        it('grants normally without reserving a slot', async () => {
            const claim = await limiter.claimOrReserve(req, 60_000)
            expect(claim).toEqual({ granted: 1, retryAfterMs: null, reserved: false })
        })

        it.each([
            ['no earlier slot', {}],
            ['an earlier slot that the stored time already passed', { resv: 100_000 }],
        ])(
            'waits from the stored time for only the missing tokens when the Valkey clock steps backward, with %s',
            async (_case, cursor) => {
                const key = `${RESERVE_KEY}/clock-step-${randomUUID()}`
                await redis.useClient({ name: 'test-seed' }, async (client) => {
                    const [seconds, micros] = await client.time()
                    const nowMs = Number(seconds) * 1000 + Math.floor(Number(micros) / 1000)
                    const fields: Record<string, string> = { ts: String(nowMs + 400_000), pool: '0.5' }
                    if ('resv' in cursor) {
                        fields.resv = String(nowMs + cursor.resv)
                    }
                    await client.hset(key, fields)
                })

                const claim = await limiter.claimOrReserve({ ...req, key, refillPerSecond: 0.005 }, 3_600_000)

                expect(claim).toMatchObject({ granted: 0, reserved: true })
                expect(claim.retryAfterMs).toBeGreaterThan(440_000)
                expect(claim.retryAfterMs).toBeLessThanOrEqual(520_000)
            }
        )

        it('hands successive denials distinct, later slots', async () => {
            // Drain the bucket so every claim below is a full denial. At 2 tokens/s each
            // reservation advances the slot cursor by 500ms, so three denied callers park
            // at three different times instead of all retrying against the next token.
            await limiter.claimUpTo({ ...req, requested: 2 })

            const first = await limiter.claimOrReserve(req, 60_000)
            const second = await limiter.claimOrReserve(req, 60_000)
            const third = await limiter.claimOrReserve(req, 60_000)

            expect(first.granted).toBe(0)
            expect(first.retryAfterMs).toBeGreaterThan(0)
            // Strictly later each time; the spacing is ~500ms minus wall-clock elapsed
            // between calls, so bound it loosely rather than exactly.
            expect(second.retryAfterMs!).toBeGreaterThan(first.retryAfterMs!)
            expect(third.retryAfterMs!).toBeGreaterThan(second.retryAfterMs!)
            expect(third.retryAfterMs!).toBeLessThanOrEqual(1_500)
            // All three got their own slot, so each can park on it exactly.
            expect([first.reserved, second.reserved, third.reserved]).toEqual([true, true, true])
        })

        it('charges the first denial only for the tokens the bucket is short of', async () => {
            // One token takes 4s to refill. Drain the bucket, wait 1s so a quarter of a
            // token is back, then get denied. The slot must only cover what is still
            // missing (~3s), not the full 4s: the quarter token is credit already earned.
            const partialReq = { key: `${RESERVE_KEY}/partial`, requested: 1, capacity: 1, refillPerSecond: 0.25 }
            await limiter.claimUpTo(partialReq)
            await new Promise((resolve) => setTimeout(resolve, 1_000))

            const denial = await limiter.claimOrReserve(partialReq, 60_000)

            expect(denial.granted).toBe(0)
            expect(denial.reserved).toBe(true)
            // A slow test runner only makes the slot shorter (more refill happened).
            // Charging the full interval would report 4s and fail this bound.
            expect(denial.retryAfterMs).toBeGreaterThan(0)
            expect(denial.retryAfterMs).toBeLessThanOrEqual(3_000)
        })

        it('stops advancing the cursor at the horizon', async () => {
            // One 1s slot fits the 1s horizon. The first denial takes it; everyone after
            // just gets "come back in 1s" with no slot, so the cursor cannot run away.
            const slowReq = { key: `${RESERVE_KEY}/capped`, requested: 1, capacity: 1, refillPerSecond: 1 }
            await limiter.claimUpTo({ ...slowReq })

            const first = await limiter.claimOrReserve(slowReq, 1_000)
            const second = await limiter.claimOrReserve(slowReq, 1_000)
            const third = await limiter.claimOrReserve(slowReq, 1_000)

            expect(first.retryAfterMs).toBeLessThanOrEqual(1_000)
            expect(second.retryAfterMs).toBe(1_000)
            expect(third.retryAfterMs).toBe(1_000)
            // Only the first got a slot. The other two share one wake time and are told so,
            // which is the caller's cue to spread its own wake.
            expect([first.reserved, second.reserved, third.reserved]).toEqual([true, false, false])
        })
    })
})
