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

    const queueWith = (clock: ReturnType<typeof fakeClock>, refuses: (attempt: number) => boolean) =>
        queueRetryingRefusals(runs, {
            queue: () => {
                const attempt = clock.attemptsAt.push(clock.now()) - 1
                return refuses(attempt) ? Promise.reject(refusal()) : Promise.resolve()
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
            name: 'queues a refusal that clears after a last backoff shortened to fit the budget',
            stallMs: 0,
            refuses: (attempt: number) => attempt < 4,
            failed: false,
            attemptsAt: [0, 100, 300, 700, 750],
        },
        {
            name: 'fails once the budget leaves no room for another attempt',
            stallMs: 0,
            refuses: () => true,
            failed: true,
            attemptsAt: [0, 100, 300, 700, 750],
        },
        {
            name: 'fails without another attempt when a backoff wakes past the deadline',
            stallMs: BUDGET_MS,
            refuses: () => true,
            failed: true,
            attemptsAt: [0],
        },
    ])('$name', async ({ stallMs, refuses, failed, attemptsAt }) => {
        const clock = fakeClock(stallMs)

        const failure = await queueWith(clock, refuses)

        expect(failure).toEqual(
            failed ? { error: expect.objectContaining({ code: QUEUE_FULL }), mayBeQueued: [] } : null
        )
        expect(clock.attemptsAt).toEqual(attemptsAt)
    })
})
