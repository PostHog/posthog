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
        const granted = await limiter.claimUpTo({
            key: KEY,
            requested: 50,
            capacity: 50,
            refillPerSecond: 100,
        })
        expect(granted).toBeLessThan(5)
    })

    it('grants partial when fewer tokens are available than requested', async () => {
        await limiter.claimUpTo({ key: KEY, requested: 40, capacity: 50, refillPerSecond: 0 })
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
        await new Promise((resolve) => setTimeout(resolve, 200))
        const granted = await limiter.claimUpTo({
            key: KEY,
            requested: 50,
            capacity: 50,
            refillPerSecond: 100,
        })
        expect(granted).toBeGreaterThanOrEqual(10)
        expect(granted).toBeLessThanOrEqual(30)
    })

    it('atomically serializes concurrent claims so the sum never exceeds capacity', async () => {
        const N = 5
        const claims = await Promise.all(
            Array.from({ length: N }, () =>
                limiter.claimUpTo({ key: KEY, requested: 50, capacity: 50, refillPerSecond: 0 })
            )
        )
        const total = claims.reduce((a, b) => a + b, 0)
        expect(total).toBe(50)
        expect(claims.filter((c) => c > 0)).toHaveLength(1)
    })

    it('caps tokens at capacity even after long idle', async () => {
        await limiter.claimUpTo({ key: KEY, requested: 50, capacity: 50, refillPerSecond: 1000 })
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
            await limiter.claimUpTo({ key: KEY, requested: 8, capacity: 10, refillPerSecond: 0 })

            const labels = { limiter: 'ses-rate-limiter', result: 'granted_partial' }
            const before = await readCounter(labels)

            const granted = await limiter.claimUpTo({ key: KEY, requested: 5, capacity: 10, refillPerSecond: 0 })
            expect(granted).toBe(2)

            const after = await readCounter(labels)
            expect(after - before).toBe(1)
        })

        it('increments denied when the bucket is empty', async () => {
            await limiter.claimUpTo({ key: KEY, requested: 10, capacity: 10, refillPerSecond: 0 })

            const labels = { limiter: 'ses-rate-limiter', result: 'denied' }
            const before = await readCounter(labels)

            const granted = await limiter.claimUpTo({ key: KEY, requested: 5, capacity: 10, refillPerSecond: 0 })
            expect(granted).toBe(0)

            const after = await readCounter(labels)
            expect(after - before).toBe(1)
        })

        it('increments valkey_error when the Lua call throws', async () => {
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
            const req = { key: `${AON_KEY}/denied`, requested: 30, capacity: 10, refillPerSecond: 0 }
            const claim = await limiter.claimAllOrNothing(req, 600_000)
            expect(claim).toEqual({ granted: false, retryAfterMs: null, reserved: false })
            expect(await limiter.claimUpTo({ ...req, requested: 10 })).toBe(10)
        })

        it('reports on denial how long until the missing tokens accrue', async () => {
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

    describe('claimOrReserve', () => {
        const RESERVE_KEY = `${KEY}/reserve`
        const req = { key: RESERVE_KEY, requested: 1, capacity: 2, refillPerSecond: 2 }

        it('grants normally without reserving a slot', async () => {
            const claim = await limiter.claimOrReserve(req, 60_000)
            expect(claim).toEqual({ granted: 1, retryAfterMs: null, reserved: false })
        })

        it('hands successive denials distinct, later slots', async () => {
            await limiter.claimUpTo({ ...req, requested: 2 })

            const first = await limiter.claimOrReserve(req, 60_000)
            const second = await limiter.claimOrReserve(req, 60_000)
            const third = await limiter.claimOrReserve(req, 60_000)

            expect(first.granted).toBe(0)
            expect(first.retryAfterMs).toBeGreaterThan(0)
            expect(second.retryAfterMs!).toBeGreaterThan(first.retryAfterMs!)
            expect(third.retryAfterMs!).toBeGreaterThan(second.retryAfterMs!)
            expect(third.retryAfterMs!).toBeLessThanOrEqual(1_500)
            expect([first.reserved, second.reserved, third.reserved]).toEqual([true, true, true])
        })

        it('charges the first denial only for the tokens the bucket is short of', async () => {
            const partialReq = { key: `${RESERVE_KEY}/partial`, requested: 1, capacity: 1, refillPerSecond: 0.25 }
            await limiter.claimUpTo(partialReq)
            await new Promise((resolve) => setTimeout(resolve, 1_000))

            const denial = await limiter.claimOrReserve(partialReq, 60_000)

            expect(denial.granted).toBe(0)
            expect(denial.reserved).toBe(true)
            expect(denial.retryAfterMs).toBeGreaterThan(0)
            expect(denial.retryAfterMs).toBeLessThanOrEqual(3_000)
        })

        it('stops advancing the cursor at the horizon', async () => {
            const slowReq = { key: `${RESERVE_KEY}/capped`, requested: 1, capacity: 1, refillPerSecond: 1 }
            await limiter.claimUpTo({ ...slowReq })

            const first = await limiter.claimOrReserve(slowReq, 1_000)
            const second = await limiter.claimOrReserve(slowReq, 1_000)
            const third = await limiter.claimOrReserve(slowReq, 1_000)

            expect(first.retryAfterMs).toBeLessThanOrEqual(1_000)
            expect(second.retryAfterMs).toBe(1_000)
            expect(third.retryAfterMs).toBe(1_000)
            expect([first.reserved, second.reserved, third.reserved]).toEqual([true, false, false])
        })
    })
})
