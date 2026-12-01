import { chunk } from 'lodash'

import { isDefiniteRefusal } from '../services/cyclotron-v2/manager'
import { CyclotronJobInvocation } from '../types'

const FIRST_RETRY_DELAY_MS = 100
const MAX_RETRY_DELAY_MS = 2_000

export type BudgetedEnqueue = {
    queue: (invocations: CyclotronJobInvocation[]) => Promise<void>
    chunkSize: number
    parallel: boolean
    budgetMs: number
    fence: AbortSignal
}

export type BudgetedEnqueueResult = {
    failed: boolean
    failure?: unknown
    provenNotQueued: CyclotronJobInvocation[]
}

type ChunkOutcome =
    | { status: 'queued' }
    | { status: 'refused'; error?: unknown }
    | { status: 'unknown'; error: unknown }

export async function queueWithinBudget(
    invocations: CyclotronJobInvocation[],
    { queue, chunkSize, parallel, budgetMs, fence }: BudgetedEnqueue
): Promise<BudgetedEnqueueResult> {
    const deadline = Date.now() + budgetMs
    const chunks = chunk(invocations, chunkSize)
    const unclear = new AbortController()
    const stop = AbortSignal.any([fence, unclear.signal])
    const queueOnce = async (invocationChunk: CyclotronJobInvocation[]): Promise<ChunkOutcome> => {
        const outcome = await queueChunk(invocationChunk, queue, deadline, stop)
        if (outcome.status === 'unknown') {
            unclear.abort(outcome.error)
        }
        return outcome
    }
    const outcomes = parallel ? await Promise.all(chunks.map(queueOnce)) : await queueInOrder(chunks, queueOnce, stop)

    const failed =
        outcomes.find((outcome) => outcome.status === 'unknown') ??
        outcomes.find((outcome) => outcome.status !== 'queued')
    return {
        failed: failed !== undefined,
        failure: failed && 'error' in failed ? failed.error : undefined,
        provenNotQueued: chunks.flatMap((invocationChunk, index) =>
            outcomes[index].status === 'refused' ? invocationChunk : []
        ),
    }
}

async function queueInOrder(
    chunks: CyclotronJobInvocation[][],
    queueOnce: (invocationChunk: CyclotronJobInvocation[]) => Promise<ChunkOutcome>,
    fence: AbortSignal
): Promise<ChunkOutcome[]> {
    const outcomes: ChunkOutcome[] = []
    for (const invocationChunk of chunks) {
        const previous = outcomes[outcomes.length - 1]
        if (previous && previous.status !== 'queued') {
            outcomes.push({ status: 'refused' })
        } else if (fence.aborted) {
            outcomes.push({ status: 'refused', error: fence.reason })
        } else {
            outcomes.push(await queueOnce(invocationChunk))
        }
    }
    return outcomes
}

async function queueChunk(
    invocations: CyclotronJobInvocation[],
    queue: BudgetedEnqueue['queue'],
    deadline: number,
    fence: AbortSignal
): Promise<ChunkOutcome> {
    for (let retryDelayMs = FIRST_RETRY_DELAY_MS; ; retryDelayMs = Math.min(retryDelayMs * 2, MAX_RETRY_DELAY_MS)) {
        try {
            await queue(invocations)
            return { status: 'queued' }
        } catch (error) {
            if (!isDefiniteRefusal(error)) {
                return { status: 'unknown', error }
            }
            const outcome: ChunkOutcome = { status: 'refused', error }
            if (fence.aborted || Date.now() + retryDelayMs >= deadline) {
                return outcome
            }
            await delayUnlessAborted(retryDelayMs, fence)
            if (fence.aborted || Date.now() >= deadline) {
                return outcome
            }
        }
    }
}

function delayUnlessAborted(ms: number, fence: AbortSignal): Promise<void> {
    return new Promise((resolve) => {
        const done = (): void => {
            clearTimeout(timer)
            fence.removeEventListener('abort', done)
            resolve()
        }
        const timer = setTimeout(done, ms)
        fence.addEventListener('abort', done)
    })
}
