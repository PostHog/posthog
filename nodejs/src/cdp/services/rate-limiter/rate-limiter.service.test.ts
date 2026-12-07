import { randomUUID } from 'crypto'
import { register } from 'prom-client'

import { deleteKeysWithPrefix } from '~/common/redis/_tests/redis'
import { RedisV2, createRedisV2PoolFromConfig } from '~/common/redis/redis-v2'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { waitForExpect } from '~/tests/helpers/expectations'
import { Hub } from '~/types'

import { onTestClock } from './_tests/on-test-clock'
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

    describe('claimAllOrNothingUnreserved beside a worker on a larger, faster bucket', () => {
        const T0 = 1_700_000_000_000
        let key: string
        let clocked: RateLimiterService

        const at = (ms: number): void => {
            jest.spyOn(Date, 'now').mockReturnValue(T0 + ms)
        }
        const workerClaims = (requested: number): Promise<number> =>
            clocked.claimUpTo({ key, requested, capacity: 200, refillPerSecond: 400 })
        const testSendClaims = (requested: number, capacity = 50): Promise<'granted' | 'denied' | 'unavailable'> =>
            clocked.claimAllOrNothingUnreserved({ key, requested, capacity, refillPerSecond: 100 })

        beforeEach(() => {
            key = `${KEY}/unreserved/${randomUUID()}`
            clocked = new RateLimiterService(onTestClock(redis), { name: 'ses-test-sends' })
            at(0)
        })

        afterEach(() => {
            jest.restoreAllMocks()
        })

        it('keeps its debit after the worker has refilled to its capacity', async () => {
            expect(await workerClaims(10)).toBe(10)
            at(1_000)

            expect(await testSendClaims(3)).toBe('granted')

            expect(await workerClaims(200)).toBe(187)
        })

        it('grants more than its own capacity when the worker balance covers it', async () => {
            expect(await workerClaims(10)).toBe(10)

            expect(await testSendClaims(60)).toBe('granted')

            expect(await workerClaims(200)).toBe(130)
        })

        it('leaves the bucket alone when it denies', async () => {
            expect(await workerClaims(200)).toBe(200)
            at(10)

            expect(await testSendClaims(3)).toBe('denied')

            expect(await workerClaims(200)).toBe(4)
        })

        it('grants from refill at its own rate, never at the faster rate of the worker', async () => {
            expect(await workerClaims(199)).toBe(199)
            at(20)

            expect(await testSendClaims(3)).toBe('granted')
            expect(await testSendClaims(3)).toBe('denied')

            expect(await workerClaims(200)).toBe(0)
        })

        it('refills an idle bucket no further than its own capacity before it takes its share', async () => {
            expect(await workerClaims(199)).toBe(199)
            at(10_000)

            expect(await testSendClaims(3)).toBe('granted')

            expect(await workerClaims(200)).toBe(47)
        })

        it('cold-starts at its own capacity, and the worker adds the rest of its own', async () => {
            expect(await testSendClaims(3)).toBe('granted')

            expect(await workerClaims(200)).toBe(197)
        })

        it.each([
            { name: 'after a refill', spent: 50, elapsedMs: 1_000, workerGets: 197 },
            { name: 'with no refill', spent: 1, elapsedMs: 0, workerGets: 196 },
        ])(
            'charges exactly its debits when its own capacity was raised $name before the worker claimed',
            async ({ spent, elapsedMs, workerGets }) => {
                expect(await testSendClaims(spent)).toBe('granted')
                at(elapsedMs)

                expect(await testSendClaims(3, 100)).toBe('granted')

                expect(await workerClaims(200)).toBe(workerGets)
            }
        )

        it('denies a cold claim above its own capacity without starting the bucket', async () => {
            expect(await testSendClaims(51)).toBe('denied')

            expect(await workerClaims(200)).toBe(200)
        })
    })

    describe('claimOrReserve', () => {
        const RESERVE_KEY = `${KEY}/reserve`
        const req = { key: RESERVE_KEY, requested: 1, capacity: 2, refillPerSecond: 2 }

        it('grants normally without reserving a slot', async () => {
            const claim = await limiter.claimOrReserve(req, 60_000)
            expect(claim).toEqual({ granted: 1, retryAfterMs: null, reserved: false })
        })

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
