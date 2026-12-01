import { register } from 'prom-client'

import { getDefaultCommonConfig } from '~/common/config'
import { deleteKeysWithPrefix } from '~/common/redis/_tests/redis'
import { RedisV2, createRedisV2PoolFromConfig } from '~/common/redis/redis-v2'

import { ConnectionRateLimiter } from './connection-rate-limiter'

const config = getDefaultCommonConfig()

describe('ConnectionRateLimiter', () => {
    let redis: RedisV2

    beforeEach(async () => {
        jest.spyOn(Date, 'now').mockReturnValue(1_767_225_600_000)
        redis = createRedisV2PoolFromConfig({ connection: { url: config.REDIS_URL }, poolMinSize: 1, poolMaxSize: 2 })
        await deleteKeysWithPrefix(redis, '@posthog/new-connections/limiter-test:')
    })

    afterEach(() => {
        jest.restoreAllMocks()
    })

    it('shares one budget per address across pods, then refills at the configured rate', async () => {
        const options = { perSecond: 2, burst: 3, redisDeadlineMs: 5_000 }
        const [podA, podB] = [new ConnectionRateLimiter(redis, options), new ConnectionRateLimiter(redis, options)]

        expect(await podA.tryTake(['limiter-test:1.1.1.1', 'limiter-test:2.2.2.2'])).toEqual([true, true])
        expect(await podB.tryTake(['limiter-test:1.1.1.1'])).toEqual([true])
        expect(await podA.tryTake(['limiter-test:1.1.1.1'])).toEqual([true])
        expect(await podB.tryTake(['limiter-test:1.1.1.1', 'limiter-test:2.2.2.2'])).toEqual([false, true])

        jest.spyOn(Date, 'now').mockReturnValue(1_767_225_601_000)
        expect(await podA.tryTake(['limiter-test:1.1.1.1'])).toEqual([true])
        expect(await podB.tryTake(['limiter-test:1.1.1.1'])).toEqual([true])
        expect(await podA.tryTake(['limiter-test:1.1.1.1'])).toEqual([false])
    })

    it('counts a check whose reply lands while a busy event loop lags', async () => {
        const limiter = new ConnectionRateLimiter(redis, { perSecond: 1, burst: 1 })

        const check = limiter.tryTake(['limiter-test:1.1.1.1'])
        setImmediate(() => {
            const until = performance.now() + 200
            while (performance.now() < until) {}
        })

        expect(await check).toEqual([true])
    })

    it('keeps one pipeline in flight and sends the checks made meanwhile in the next', async () => {
        const pipelines: number[] = []
        let release: () => void = () => {}
        const held = new Promise<void>((resolve) => (release = resolve))
        const fake = {
            usePipeline: async (_options: unknown, build: (pipeline: unknown) => void) => {
                let commands = 0
                build({ checkRateLimitV2: () => commands++ })
                pipelines.push(commands)
                if (pipelines.length === 1) {
                    await held
                }
                return Array.from({ length: commands }, () => [null, [1, 0]])
            },
        } as unknown as RedisV2
        const limiter = new ConnectionRateLimiter(fake, { perSecond: 1, burst: 1 })

        const first = limiter.tryTake(['limiter-test:1.1.1.1'])
        await new Promise((resolve) => setImmediate(resolve))
        const later = Array.from({ length: 50 }, () => limiter.tryTake(['limiter-test:2.2.2.2']))
        await new Promise((resolve) => setImmediate(resolve))
        const inFlightWhileHeld = pipelines.length
        release()
        const answers = [await first, ...(await Promise.all(later))].flat()

        expect({ inFlightWhileHeld, pipelines, answers: new Set(answers) }).toEqual({
            inFlightWhileHeld: 1,
            pipelines: [1, 50],
            answers: new Set([true]),
        })
    })

    it('lets a check through on a malformed reply and keeps answering later checks', async () => {
        const replies = [[[null, undefined]], [[null, [1, 0]]]]
        const fake = {
            usePipeline: (_options: unknown, build: (pipeline: unknown) => void) => {
                build({ checkRateLimitV2: () => undefined })
                return Promise.resolve(replies.shift())
            },
        } as unknown as RedisV2
        const limiter = new ConnectionRateLimiter(fake, { perSecond: 1, burst: 1 })

        expect(await limiter.tryTake(['limiter-test:1.1.1.1'])).toEqual([null])
        expect(await limiter.tryTake(['limiter-test:1.1.1.1'])).toEqual([true])
    })

    it('lets every connection through when Redis does not answer', async () => {
        const unreachable = {
            usePipeline: () => Promise.reject(new Error('Redis pool redis: acquisition passed its deadline')),
        } as unknown as RedisV2
        const limiter = new ConnectionRateLimiter(unreachable, { perSecond: 1, burst: 1 })
        const unavailable = async (): Promise<number> =>
            (await register.getSingleMetric('node_request_connection_rate_limiter_unavailable_total')!.get()).values[0]
                ?.value ?? 0
        const before = await unavailable()

        expect(await limiter.tryTake(['limiter-test:1.1.1.1', 'limiter-test:1.1.1.1'])).toEqual([null, null])
        expect((await unavailable()) - before).toBe(2)
    })
})
