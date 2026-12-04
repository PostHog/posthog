import { chunk } from 'lodash'

import { isDefiniteRefusal } from '../services/cyclotron-v2/manager'
import { CyclotronJobInvocation } from '../types'

const FIRST_RETRY_DELAY_MS = 100
const MAX_RETRY_DELAY_MS = 2_000

export type RetryingEnqueue = {
    queue: (invocations: CyclotronJobInvocation[]) => Promise<void>
    chunkSize: number
    parallel: boolean
    budgetMs: number
    /** Read before every attempt after a chunk's first. */
    stopped: () => boolean
    /** Runs at the first failure, before any other chunk can start an attempt. */
    onFailure: () => void
}

export type EnqueueFailure = {
    error: unknown
    /** Runs whose chunk Postgres refused, or never saw. None of them can still be queued. */
    neverQueued: CyclotronJobInvocation[]
}

type ChunkState = 'pending' | 'attempting' | 'backing-off' | 'queued' | 'refused' | 'unclear'

/**
 * Queues chunk by chunk and retries a chunk only after a definite refusal, within the budget and while nothing has
 * stopped the retries. Resolves at the first chunk that fails, without waiting for chunks still mid-insert.
 */
export async function queueRetryingRefusals(
    invocations: CyclotronJobInvocation[],
    options: RetryingEnqueue
): Promise<EnqueueFailure | null> {
    const deadline = Date.now() + options.budgetMs
    const chunks = chunk(invocations, options.chunkSize)
    const states: ChunkState[] = chunks.map(() => 'pending')
    let failure: EnqueueFailure | null = null
    let settleFailure: (failure: EnqueueFailure) => void = () => {}
    const failed = new Promise<EnqueueFailure>((resolve) => {
        settleFailure = resolve
    })
    const stopped = (): boolean => failure !== null || options.stopped()

    const fail = (error: unknown): void => {
        if (failure) {
            return
        }
        options.onFailure()
        const neverQueued = chunks.flatMap((invocationChunk, index) =>
            ['pending', 'backing-off', 'refused'].includes(states[index]) ? invocationChunk : []
        )
        failure = { error, neverQueued }
        settleFailure(failure)
    }

    const queueChunk = async (index: number): Promise<void> => {
        for (let delayMs = FIRST_RETRY_DELAY_MS; ; delayMs = Math.min(delayMs * 2, MAX_RETRY_DELAY_MS)) {
            states[index] = 'attempting'
            try {
                await options.queue(chunks[index])
                states[index] = 'queued'
                return
            } catch (error) {
                if (!isDefiniteRefusal(error)) {
                    states[index] = 'unclear'
                    fail(error)
                    return
                }
                states[index] = 'backing-off'
                if (stopped() || Date.now() + delayMs >= deadline) {
                    states[index] = 'refused'
                    fail(error)
                    return
                }
                await backOff(delayMs, failed)
                if (stopped()) {
                    states[index] = 'refused'
                    fail(error)
                    return
                }
            }
        }
    }

    const queueAll = async (): Promise<void> => {
        if (options.parallel) {
            await Promise.all(chunks.map((_, index) => queueChunk(index)))
            return
        }
        for (let index = 0; index < chunks.length && !failure; index++) {
            await queueChunk(index)
        }
    }

    return await Promise.race([queueAll().then(() => failure), failed])
}

function backOff(delayMs: number, failed: Promise<unknown>): Promise<void> {
    let timer: NodeJS.Timeout | undefined
    const elapsed = new Promise<void>((resolve) => {
        timer = setTimeout(resolve, delayMs)
    })
    return Promise.race([elapsed, failed.then(() => undefined)]).finally(() => clearTimeout(timer))
}
