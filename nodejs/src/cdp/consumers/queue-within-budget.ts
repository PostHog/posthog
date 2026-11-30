import { chunk } from 'lodash'
import { DatabaseError } from 'pg'

import { delay } from '~/common/utils/utils'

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

type Attempt = (invocations: CyclotronJobInvocation[]) => Promise<void>

export async function queueWithinBudget(
    invocations: CyclotronJobInvocation[],
    { queue, chunkSize, parallel, budgetMs, fence }: BudgetedEnqueue
): Promise<BudgetedEnqueueResult> {
    const deadline = Date.now() + budgetMs
    const attempt: Attempt = (invocationChunk) => queue(invocationChunk, deadline)
    const chunks = chunk(invocations, chunkSize)
    const outcomes = parallel
        ? await Promise.all(chunks.map((invocationChunk) => queueChunk(invocationChunk, attempt, deadline, fence)))
        : await queueInOrder(chunks, attempt, deadline, fence)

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
    attempt: Attempt,
    deadline: number,
    fence: AbortSignal
): Promise<ChunkOutcome[]> {
    const outcomes: ChunkOutcome[] = []
    for (const invocationChunk of chunks) {
        const previous = outcomes[outcomes.length - 1]
        outcomes.push(
            previous && previous.status !== 'queued'
                ? { status: 'refused' }
                : await queueChunk(invocationChunk, attempt, deadline, fence)
        )
    }
    return outcomes
}

async function queueChunk(
    invocations: CyclotronJobInvocation[],
    attempt: Attempt,
    deadline: number,
    fence: AbortSignal
): Promise<ChunkOutcome> {
    let mayHaveCommitted = false
    for (let retryDelayMs = FIRST_RETRY_DELAY_MS; ; retryDelayMs = Math.min(retryDelayMs * 2, MAX_RETRY_DELAY_MS)) {
        try {
            await attempt(invocations)
            return { status: 'queued' }
        } catch (error) {
            if (mayHaveCommitted && isJobIdTaken(error)) {
                return { status: 'queued' }
            }
            mayHaveCommitted ||= !isRefused(error)
            if (fence.aborted || Date.now() + retryDelayMs >= deadline) {
                return mayHaveCommitted ? { status: 'unknown', error } : { status: 'refused', error }
            }
            await delay(retryDelayMs)
        }
    }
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
