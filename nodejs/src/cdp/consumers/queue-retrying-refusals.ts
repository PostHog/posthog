import { chunk } from 'lodash'
import { performance } from 'perf_hooks'
import { setTimeout as sleep } from 'timers/promises'

import { isDefiniteRefusal, isUnknownStatementOutcome } from '../services/cyclotron-v2/manager'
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
    const chunks = chunk(invocations, options.chunkSize).map((runs) => ({ runs, mayHaveWritten: false }))
    let failure: EnqueueFailure | null = null
    let settleFailure: (failure: EnqueueFailure) => void = () => {}
    const failed = new Promise<EnqueueFailure>((resolve) => {
        settleFailure = resolve
    })

    const fail = (error: unknown): void => {
        if (failure) {
            return
        }
        failure = { error, mayBeQueued: chunks.flatMap((c) => (c.mayHaveWritten ? c.runs : [])) }
        options.onFailure(error)
        settleFailure(failure)
    }
    const failOnFence = (): void => fail(options.fence.reason)
    options.fence.addEventListener('abort', failOnFence, { once: true })

    const retriesStopped = (): boolean => failure !== null || options.fence.aborted || options.consumerEnding()
    const timeLeft = (): number => deadline - clock.now()

    const queueChunk = async (c: (typeof chunks)[number]): Promise<void> => {
        let outcomeUnknown = false
        for (let delayMs = FIRST_RETRY_DELAY_MS; !failure; delayMs = Math.min(delayMs * 2, MAX_RETRY_DELAY_MS)) {
            c.mayHaveWritten = true
            try {
                await options.queue(c.runs)
                return
            } catch (error) {
                const unknown = isUnknownStatementOutcome(error)
                if (!unknown && !isDefiniteRefusal(error)) {
                    return fail(error)
                }
                outcomeUnknown ||= unknown
                c.mayHaveWritten = outcomeUnknown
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
            if (failure) {
                return
            }
            await queueChunk(c)
        }
    }

    try {
        return await Promise.race([queueAll().then(() => failure), failed])
    } finally {
        options.fence.removeEventListener('abort', failOnFence)
    }
}
