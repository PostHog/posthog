import { chunk } from 'lodash'
import { performance } from 'perf_hooks'
import { setTimeout as sleep } from 'timers/promises'

import { isDefiniteRefusal } from '../services/cyclotron-v2/manager'
import { CyclotronJobInvocation } from '../types'

const FIRST_RETRY_DELAY_MS = 100
const MAX_RETRY_DELAY_MS = 2_000
const LAST_ATTEMPT_HEADROOM_MS = 250
export const MIN_RETRY_BUDGET_MS = 4 * LAST_ATTEMPT_HEADROOM_MS

export type RetryClock = { now: () => number; sleep: (ms: number) => Promise<void> }

const realClock: RetryClock = { now: () => performance.now(), sleep: (ms) => sleep(ms) }

export type RetryingEnqueue = {
    queue: (invocations: CyclotronJobInvocation[]) => Promise<void>
    chunkSize: number
    parallel: boolean
    budgetMs: number
    fence: AbortSignal
    consumerEnding: () => boolean
    onFailure: (error: unknown) => void
    clock?: RetryClock
}

export type EnqueueFailure = {
    error: unknown
    mayBeQueued: CyclotronJobInvocation[]
}

export async function queueRetryingRefusals(
    invocations: CyclotronJobInvocation[],
    options: RetryingEnqueue
): Promise<EnqueueFailure | null> {
    const clock = options.clock ?? realClock
    const deadline = clock.now() + options.budgetMs
    const chunks = chunk(invocations, options.chunkSize).map((runs) => ({
        runs,
        attempted: false,
        mayHaveWritten: false,
    }))
    let failure: EnqueueFailure | null = null
    let settleFailure: (failure: EnqueueFailure) => void = () => {}
    const failed = new Promise<EnqueueFailure>((resolve) => {
        settleFailure = resolve
    })

    let failedOutside = false
    const fail = (error: unknown): void => {
        if (failure) {
            return
        }
        failure = {
            error,
            mayBeQueued: chunks.flatMap((c) => (c.mayHaveWritten || (failedOutside && !c.attempted) ? c.runs : [])),
        }
        options.onFailure(error)
        settleFailure(failure)
    }
    const failOnFence = (): void => {
        failedOutside = failure === null
        fail(options.fence.reason)
    }
    options.fence.addEventListener('abort', failOnFence, { once: true })

    const retriesStopped = (): boolean => failure !== null || options.fence.aborted || options.consumerEnding()
    const timeLeft = (): number => deadline - clock.now()

    const queueChunk = async (c: (typeof chunks)[number]): Promise<void> => {
        if (failure && !failedOutside) {
            return
        }
        c.attempted = true
        for (let delayMs = FIRST_RETRY_DELAY_MS; ; delayMs = Math.min(delayMs * 2, MAX_RETRY_DELAY_MS)) {
            c.mayHaveWritten = true
            try {
                await options.queue(c.runs)
                return
            } catch (error) {
                if (!isDefiniteRefusal(error)) {
                    return fail(error)
                }
                c.mayHaveWritten = false
                if (retriesStopped() || timeLeft() <= LAST_ATTEMPT_HEADROOM_MS) {
                    return fail(error)
                }
                await clock.sleep(Math.min(delayMs, timeLeft() - LAST_ATTEMPT_HEADROOM_MS))
                if (retriesStopped() || timeLeft() <= 0) {
                    return fail(error)
                }
            }
        }
    }

    const queueAll = async (): Promise<void> => {
        if (options.parallel) {
            await Promise.all(chunks.map(queueChunk))
            return
        }
        for (const c of chunks) {
            await queueChunk(c)
        }
    }

    try {
        return await Promise.race([queueAll().then(() => failure), failed])
    } finally {
        options.fence.removeEventListener('abort', failOnFence)
    }
}
