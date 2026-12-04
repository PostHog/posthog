import { QUEUE_FULL } from '../services/cyclotron-v2/manager'
import { CyclotronJobInvocation } from '../types'
import { RetryClock, queueRetryingRefusals } from './queue-retrying-refusals'

const BUDGET_MS = 1_000

const refusal = (): Error => Object.assign(new Error('queue full'), { code: QUEUE_FULL })

describe('queueRetryingRefusals', () => {
    const runs = [{ id: 'run-1' }, { id: 'run-2' }] as CyclotronJobInvocation[]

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

    const queueWith = (clock: ReturnType<typeof fakeClock>, recoversAt: number, stored: CyclotronJobInvocation[]) => {
        const fence = new AbortController()
        return queueRetryingRefusals(runs, {
            queue: (chunk) => {
                clock.attemptsAt.push(clock.now())
                if (clock.now() < recoversAt) {
                    return Promise.reject(refusal())
                }
                stored.push(...chunk)
                return Promise.resolve()
            },
            chunkSize: 1,
            parallel: false,
            budgetMs: BUDGET_MS,
            fence: fence.signal,
            consumerEnding: () => false,
            onFailure: (error) => fence.abort(error),
            clock,
        })
    }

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

    it('still submits untried chunks once and keeps their claims when another task fails the batch', async () => {
        const fence = new AbortController()
        const stored: CyclotronJobInvocation[] = []
        let releaseFirstInsert = (): void => {}
        let secondInsertStarted = (): void => {}
        const secondInsert = new Promise<void>((resolve) => (secondInsertStarted = resolve))

        const result = queueRetryingRefusals(runs, {
            queue: async (chunk) => {
                if (stored.length === 0) {
                    await new Promise<void>((resolve) => (releaseFirstInsert = resolve))
                } else {
                    secondInsertStarted()
                }
                stored.push(...chunk)
            },
            chunkSize: 1,
            parallel: false,
            budgetMs: BUDGET_MS,
            fence: fence.signal,
            consumerEnding: () => false,
            onFailure: () => {},
            clock: fakeClock(),
        })
        await new Promise((resolve) => setImmediate(resolve))
        fence.abort(new Error('a sibling task failed'))
        const failure = await result
        releaseFirstInsert()
        await secondInsert

        expect(failure?.mayBeQueued).toEqual(runs)
        expect(stored).toEqual(runs)
    })
})
