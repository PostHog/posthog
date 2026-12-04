import { chunk } from 'lodash'
import { performance } from 'perf_hooks'
import { setTimeout as sleep } from 'timers/promises'

import { isDefiniteRefusal } from '../services/cyclotron-v2/manager'
import { CyclotronJobInvocation } from '../types'

const FIRST_RETRY_DELAY_MS = 100
const MAX_RETRY_DELAY_MS = 2_000

export type RetryingEnqueue = {
    queue: (invocations: CyclotronJobInvocation[]) => Promise<void>
    chunkSize: number
    parallel: boolean
    budgetMs: number
    /** No chunk retries once it is aborted. An abort during the call fails the call at once. */
    fence: AbortSignal
    /** Read before every attempt after a chunk's first. */
    stopped: () => boolean
    /** Runs at the first failure, before any other chunk can start an attempt. */
    onFailure: (error: unknown) => void
}

export type EnqueueFailure = {
    error: unknown
    /** Runs whose chunk may have written. Every other run was refused, or never sent. */
    mayBeQueued: CyclotronJobInvocation[]
}

/**
 * Queues chunk by chunk and retries a chunk only after a definite refusal, within the budget and while nothing has
 * stopped the retries. Resolves at the first chunk that fails, without waiting for chunks still mid-insert.
 */
export async function queueRetryingRefusals(
    invocations: CyclotronJobInvocation[],
    options: RetryingEnqueue
): Promise<EnqueueFailure | null> {
    const deadline = performance.now() + options.budgetMs
    const chunks = chunk(invocations, options.chunkSize).map((runs) => ({ runs, mayHaveWritten: false }))
    const wake = new AbortController()
    const backoffEnds = AbortSignal.any([options.fence, wake.signal])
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
        wake.abort()
        options.onFailure(error)
        settleFailure(failure)
    }
    // A fence that is already down blocks retries only, so a replay still makes its first attempts.
    const failOnFence = (): void => fail(options.fence.reason)
    options.fence.addEventListener('abort', failOnFence, { once: true })

    const mayRetryAfter = (delayMs: number): boolean =>
        !failure && !options.fence.aborted && !options.stopped() && performance.now() + delayMs < deadline

    const queueChunk = async (c: (typeof chunks)[number]): Promise<void> => {
        for (let delayMs = FIRST_RETRY_DELAY_MS; !failure; delayMs = Math.min(delayMs * 2, MAX_RETRY_DELAY_MS)) {
            c.mayHaveWritten = true
            try {
                await options.queue(c.runs)
                return
            } catch (error) {
                if (!isDefiniteRefusal(error)) {
                    return fail(error)
                }
                c.mayHaveWritten = false
                if (!mayRetryAfter(delayMs)) {
                    return fail(error)
                }
                await sleep(delayMs, undefined, { signal: backoffEnds }).catch(() => {})
                if (!mayRetryAfter(0)) {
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
