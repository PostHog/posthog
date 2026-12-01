import { chunk } from 'lodash'
import { DatabaseError } from 'pg'

import { CyclotronEnqueueRefusedError } from '../services/cyclotron-v2/manager'
import { CyclotronJobInvocation } from '../types'

const FIRST_RETRY_DELAY_MS = 100
const MAX_RETRY_DELAY_MS = 2_000
const UNIQUE_VIOLATION = '23505'
const JOB_ID_KEY = 'cyclotron_jobs_pkey'
const CONNECTION_LOST_SQLSTATE_PREFIXES = ['08', '57P']

export type BudgetedEnqueue = {
    queue: (invocations: CyclotronJobInvocation[], deadline: number) => Promise<void>
    chunkSize: number
    parallel: boolean
    budgetMs: number
    fence: AbortSignal
}

export type BudgetedEnqueueResult = {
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
    const outcomes = parallel
        ? await Promise.all(chunks.map((invocationChunk) => queueChunk(invocationChunk, queue, deadline, fence)))
        : await queueInOrder(chunks, queue, deadline, fence)

    const failed = outcomes.find((outcome) => outcome.status !== 'queued')
    return {
        failure: failed && 'error' in failed ? failed.error : undefined,
        provenNotQueued: chunks.flatMap((invocationChunk, index) =>
            outcomes[index].status === 'refused' ? invocationChunk : []
        ),
    }
}

async function queueInOrder(
    chunks: CyclotronJobInvocation[][],
    queue: BudgetedEnqueue['queue'],
    deadline: number,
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
            outcomes.push(await queueChunk(invocationChunk, queue, deadline, fence))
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
    let mayHaveCommitted = false
    for (let retryDelayMs = FIRST_RETRY_DELAY_MS; ; retryDelayMs = Math.min(retryDelayMs * 2, MAX_RETRY_DELAY_MS)) {
        try {
            await queue(invocations, deadline)
            return { status: 'queued' }
        } catch (error) {
            if (mayHaveCommitted && isJobIdTaken(error)) {
                return { status: 'queued' }
            }
            mayHaveCommitted ||= !isRefused(error)
            const outcome: ChunkOutcome = mayHaveCommitted ? { status: 'unknown', error } : { status: 'refused', error }
            if (fence.aborted || Date.now() + retryDelayMs >= deadline) {
                return outcome
            }
            await delayUnlessAborted(retryDelayMs, fence)
            if (fence.aborted) {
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

function isJobIdTaken(error: unknown): boolean {
    return error instanceof DatabaseError && error.code === UNIQUE_VIOLATION && error.constraint === JOB_ID_KEY
}

function isRefused(error: unknown): boolean {
    if (error instanceof CyclotronEnqueueRefusedError) {
        return true
    }
    return (
        error instanceof DatabaseError &&
        error.code !== undefined &&
        !CONNECTION_LOST_SQLSTATE_PREFIXES.some((prefix) => error.code!.startsWith(prefix))
    )
}
