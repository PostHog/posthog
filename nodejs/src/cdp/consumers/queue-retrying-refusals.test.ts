import { QUEUE_FULL } from '../services/cyclotron-v2/manager'
import { CyclotronJobInvocation } from '../types'
import { RetryClock, queueRetryingRefusals } from './queue-retrying-refusals'

const BUDGET_MS = 1_000

const refusal = (): Error => Object.assign(new Error('queue full'), { code: QUEUE_FULL })

describe('queueRetryingRefusals', () => {
    const runs = [{ id: 'run-1' }] as CyclotronJobInvocation[]

    const fakeClock = (stallMs = 0): RetryClock & { attemptsAt: number[] } => {
        let now = 0
        let stalled = false
        return {
            attemptsAt: [],
            now: () => now,
            sleep: (ms) => {
                now += ms
                if (!stalled) {
                    now += stallMs
                    stalled = true
                }
                return new Promise((resolve) => setImmediate(resolve))
            },
        }
    }

    const queueWith = (clock: ReturnType<typeof fakeClock>, recoversAt: number, stored: CyclotronJobInvocation[]) =>
        queueRetryingRefusals(runs, {
            queue: (chunk) => {
                clock.attemptsAt.push(clock.now())
                if (clock.now() < recoversAt) {
                    return Promise.reject(refusal())
                }
                stored.push(...chunk)
                return Promise.resolve()
            },
            chunkSize: 100,
            parallel: false,
            budgetMs: BUDGET_MS,
            fence: new AbortController().signal,
            consumerEnding: () => false,
            onFailure: () => {},
            clock,
        })

    it.each([
        {
            name: 'queues a refusal that clears inside the last stretch of the budget',
            stallMs: 0,
            recoversAt: 720,
            failed: false,
        },
        {
            name: 'fails once the budget leaves no room for another attempt',
            stallMs: 0,
            recoversAt: Infinity,
            failed: true,
        },
        {
            name: 'fails without another attempt when a backoff wakes past the deadline',
            stallMs: BUDGET_MS,
            recoversAt: Infinity,
            failed: true,
        },
    ])('$name', async ({ stallMs, recoversAt, failed }) => {
        const clock = fakeClock(stallMs)
        const stored: CyclotronJobInvocation[] = []

        const failure = await queueWith(clock, recoversAt, stored)

        expect(failure).toEqual(
            failed ? { error: expect.objectContaining({ code: QUEUE_FULL }), mayBeQueued: [] } : null
        )
        expect(stored).toEqual(failed ? [] : runs)
        expect(Math.max(...clock.attemptsAt)).toBeLessThan(BUDGET_MS)
    })

    it.each([
        { name: 'queues a run once when the retry after an unknown outcome succeeds', then: null },
        { name: 'holds the claims when the retry finds the rows already stored', then: '23505' },
        { name: 'holds the claims when every attempt answers an unknown outcome', then: '40003' },
        { name: 'holds the claims when refusals follow an unknown outcome', then: QUEUE_FULL },
    ])('$name', async ({ then }) => {
        const clock = fakeClock()
        const stored: CyclotronJobInvocation[] = []

        const failure = await queueRetryingRefusals(runs, {
            queue: (chunk) => {
                const code = clock.attemptsAt.length === 0 ? '40003' : then
                clock.attemptsAt.push(clock.now())
                if (code) {
                    return Promise.reject(Object.assign(new Error(code), { code, severity: 'ERROR' }))
                }
                stored.push(...chunk)
                return Promise.resolve()
            },
            chunkSize: 100,
            parallel: false,
            budgetMs: BUDGET_MS,
            fence: new AbortController().signal,
            consumerEnding: () => false,
            onFailure: () => {},
            clock,
        })

        expect(failure).toEqual(then ? { error: expect.objectContaining({ code: then }), mayBeQueued: runs } : null)
        expect(stored).toEqual(then ? [] : runs)
        expect(clock.attemptsAt.length).toBeGreaterThan(1)
        expect(Math.max(...clock.attemptsAt)).toBeLessThan(BUDGET_MS)
    })
})
