import { chunk } from 'lodash'
import { DatabaseError } from 'pg'

import { delay } from '~/common/utils/utils'

import { CyclotronJobInvocation } from '../types'

const FIRST_RETRY_DELAY_MS = 100
const MAX_RETRY_DELAY_MS = 2_000
const UNIQUE_VIOLATION = '23505'
const JOB_ID_KEY = 'cyclotron_jobs_pkey'
const CONNECTION_LOST_SQLSTATE_PREFIXES = ['08', '57P']

export type BudgetedEnqueue = {
    queue: (invocations: CyclotronJobInvocation[]) => Promise<void>
    chunkSize: number
    parallel: boolean
    budgetMs: number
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
    { queue, chunkSize, parallel, budgetMs }: BudgetedEnqueue
): Promise<BudgetedEnqueueResult> {
    const deadline = Date.now() + budgetMs
    const chunks = chunk(invocations, chunkSize)
    const outcomes = parallel
        ? await Promise.all(chunks.map((invocationChunk) => queueChunk(invocationChunk, queue, deadline)))
        : await queueInOrder(chunks, queue, deadline)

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
    deadline: number
): Promise<ChunkOutcome[]> {
    const outcomes: ChunkOutcome[] = []
    for (const invocationChunk of chunks) {
        const previous = outcomes[outcomes.length - 1]
        outcomes.push(
            previous && previous.status !== 'queued'
                ? { status: 'refused' }
                : await queueChunk(invocationChunk, queue, deadline)
        )
    }
    return outcomes
}

async function queueChunk(
    invocations: CyclotronJobInvocation[],
    queue: BudgetedEnqueue['queue'],
    deadline: number
): Promise<ChunkOutcome> {
    let mayHaveCommitted = false
    for (let retryDelayMs = FIRST_RETRY_DELAY_MS; ; retryDelayMs = Math.min(retryDelayMs * 2, MAX_RETRY_DELAY_MS)) {
        try {
            await queue(invocations)
            return { status: 'queued' }
        } catch (error) {
            if (mayHaveCommitted && isJobIdTaken(error)) {
                return { status: 'queued' }
            }
            mayHaveCommitted ||= !isRefusedStatement(error)
            if (Date.now() + retryDelayMs >= deadline) {
                return mayHaveCommitted ? { status: 'unknown', error } : { status: 'refused', error }
            }
            await delay(retryDelayMs)
        }
    }
}

function isJobIdTaken(error: unknown): boolean {
    return error instanceof DatabaseError && error.code === UNIQUE_VIOLATION && error.constraint === JOB_ID_KEY
}

function isRefusedStatement(error: unknown): boolean {
    return (
        error instanceof DatabaseError &&
        error.code !== undefined &&
        !CONNECTION_LOST_SQLSTATE_PREFIXES.some((prefix) => error.code!.startsWith(prefix))
    )
}
