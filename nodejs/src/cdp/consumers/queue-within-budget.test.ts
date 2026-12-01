import { DatabaseError } from 'pg'

import { CyclotronEnqueueRefusedError } from '../services/cyclotron-v2/manager'
import { CyclotronJobInvocation } from '../types'
import { BudgetedEnqueueResult, queueWithinBudget } from './queue-within-budget'

const BUDGET_MS = 1_000

const pgError = (code: string): DatabaseError => {
    const error = new DatabaseError(`pg ${code}`, 0, 'error')
    error.code = code
    return error
}

const refusedTable = (): Error => pgError('42P01')
const connectionLost = (): Error => new Error('Connection terminated unexpectedly')
const queueFull = (): Error => new CyclotronEnqueueRefusedError('Cyclotron V2 queue is full')
const connectRefused = (): Error =>
    Object.assign(new Error('connect ECONNREFUSED 127.0.0.1:5432'), { code: 'ECONNREFUSED' })

const invocationsOf = (count: number): CyclotronJobInvocation[] =>
    Array.from({ length: count }, (_, index) => ({ id: `run-${index}` }) as CyclotronJobInvocation)

type Answer = (attempt: number, ids: string[]) => Error | undefined

const enqueueAnswering = (answer: Answer) => {
    let attempts = 0
    const stored: string[] = []
    const queue = (invocations: CyclotronJobInvocation[]): Promise<void> => {
        const ids = invocations.map((invocation) => invocation.id)
        const error = answer(attempts++, ids)
        if (error) {
            return Promise.reject(error)
        }
        stored.push(...ids)
        return Promise.resolve()
    }
    return { queue, stored }
}

const run = async (
    invocations: CyclotronJobInvocation[],
    answer: Answer,
    { parallel = true, chunkSize = 100, fence = new AbortController().signal } = {}
) => {
    const { queue, stored } = enqueueAnswering(answer)
    const started = Date.now()
    const result = queueWithinBudget(invocations, { queue, chunkSize, parallel, budgetMs: BUDGET_MS, fence }).then(
        (outcome) => ({ ...outcome, settledAfterMs: Date.now() - started })
    )
    await jest.runAllTimersAsync()
    return { ...(await result), stored }
}

describe('queueWithinBudget', () => {
    beforeEach(() => {
        jest.useFakeTimers()
    })

    afterEach(() => {
        jest.useRealTimers()
    })

    it.each([
        { name: 'a refused table', first: refusedTable },
        { name: 'a full queue', first: queueFull },
        { name: 'a refused connect', first: connectRefused },
        { name: 'a server still starting up', first: () => pgError('57P03') },
    ])('queues a chunk that a retry inserts after $name', async ({ first }) => {
        const result = await run(invocationsOf(2), (attempt) => (attempt === 0 ? first() : undefined))

        expect(result.failure).toBeUndefined()
        expect(result.stored).toEqual(['run-0', 'run-1'])
    })

    it.each([
        { name: 'refused table', error: refusedTable, recoversAfterMs: BUDGET_MS / 2, stored: ['run-0', 'run-1'] },
        { name: 'full queue', error: queueFull, recoversAfterMs: BUDGET_MS / 2, stored: ['run-0', 'run-1'] },
        { name: 'refused table', error: refusedTable, recoversAfterMs: BUDGET_MS + 200, stored: [] },
        { name: 'full queue', error: queueFull, recoversAfterMs: BUDGET_MS + 200, stored: [] },
    ])(
        'retries a $name that clears after $recoversAfterMs ms within the budget only',
        async ({ error, recoversAfterMs, stored }) => {
            const recoversAt = Date.now() + recoversAfterMs
            const result = await run(invocationsOf(2), () => (Date.now() < recoversAt ? error() : undefined))

            expect(result.stored).toEqual(stored)
            expect(result.failure === undefined).toBe(stored.length > 0)
            expect(result.settledAfterMs).toBeLessThanOrEqual(BUDGET_MS)
            expect(result.provenNotQueued.map((invocation) => invocation.id)).toEqual(
                stored.length > 0 ? [] : ['run-0', 'run-1']
            )
        }
    )

    it.each([
        { name: 'a lost connection', error: connectionLost },
        { name: 'a terminated backend', error: () => pgError('57P01') },
        { name: 'a broken connection', error: () => pgError('08006') },
    ])(
        'fails a chunk at once after $name, which may have committed it, and keeps it out of the proven list',
        async ({ error }) => {
            const first = error()
            const result = await run(invocationsOf(1), (attempt) => (attempt === 0 ? first : undefined))

            expect(result.failure).toBe(first)
            expect(result.stored).toEqual([])
            expect(result.settledAfterMs).toBe(0)
            expect(result.provenNotQueued).toEqual([])
        }
    )

    it('fails a chunk rejected without a reason', async () => {
        const result = await queueWithinBudget(invocationsOf(1), {
            queue: () => Promise.reject(undefined),
            chunkSize: 100,
            parallel: true,
            budgetMs: BUDGET_MS,
            fence: new AbortController().signal,
        })

        expect(result.failed).toBe(true)
        expect(result.provenNotQueued).toEqual([])
    })

    it.each([
        { name: 'is refused past the budget', error: refusedTable, provenNotQueued: ['run-0'] },
        { name: 'may have committed', error: connectionLost, provenNotQueued: [] },
    ])('fails once a chunk $name, without waiting for a chunk still in flight', async ({ error, provenNotQueued }) => {
        const failure = error()
        let result: BudgetedEnqueueResult | undefined
        void queueWithinBudget(invocationsOf(2), {
            queue: (invocations) =>
                invocations[0].id === 'run-1' ? new Promise<void>(() => {}) : Promise.reject(failure),
            chunkSize: 1,
            parallel: true,
            budgetMs: BUDGET_MS,
            fence: new AbortController().signal,
        }).then((outcome) => {
            result = outcome
        })

        await jest.runAllTimersAsync()

        expect(result?.failed).toBe(true)
        expect(result?.failure).toBe(failure)
        expect(result?.provenNotQueued.map((invocation) => invocation.id)).toEqual(provenNotQueued)
    })

    it('stops retrying a refused chunk once another chunk of the batch may have committed', async () => {
        const refusedOnce = new Set<string>()
        const lost = connectionLost()
        const result = await run(
            invocationsOf(2),
            (_, ids) => {
                if (ids[0] === 'run-1') {
                    return lost
                }
                if (!refusedOnce.has(ids[0])) {
                    refusedOnce.add(ids[0])
                    return refusedTable()
                }
                return undefined
            },
            { chunkSize: 1 }
        )

        expect(result.failure).toBe(lost)
        expect(result.stored).toEqual([])
        expect(result.provenNotQueued.map((invocation) => invocation.id)).toEqual(['run-0'])
    })

    it.each([
        { name: 'with the failed attempt', closeAfterMs: 0, close: (fence: AbortController) => fence.abort() },
        {
            name: 'during the backoff',
            closeAfterMs: 50,
            close: (fence: AbortController) => setTimeout(() => fence.abort(), 50),
        },
    ])('stops retrying once the fence closes $name', async ({ closeAfterMs, close }) => {
        const fence = new AbortController()
        const result = await run(
            invocationsOf(1),
            (attempt) => {
                if (attempt > 0) {
                    return undefined
                }
                close(fence)
                return refusedTable()
            },
            { fence: fence.signal }
        )

        expect(result.stored).toEqual([])
        expect(result.settledAfterMs).toBe(closeAfterMs)
        expect(result.provenNotQueued.map((invocation) => invocation.id)).toEqual(['run-0'])
    })

    it('never attempts a chunk in order after the fence closes', async () => {
        const fence = new AbortController()
        const result = await run(
            invocationsOf(3),
            () => {
                fence.abort()
                return undefined
            },
            { parallel: false, chunkSize: 1, fence: fence.signal }
        )

        expect(result.failure).toBeDefined()
        expect(result.stored).toEqual(['run-0'])
        expect(result.provenNotQueued.map((invocation) => invocation.id)).toEqual(['run-1', 'run-2'])
    })

    it('queues chunks in order and never attempts the chunks after one that failed', async () => {
        const result = await run(invocationsOf(3), (_, ids) => (ids[0] === 'run-1' ? refusedTable() : undefined), {
            parallel: false,
            chunkSize: 1,
        })

        expect(result.stored).toEqual(['run-0'])
        expect(result.provenNotQueued.map((invocation) => invocation.id)).toEqual(['run-1', 'run-2'])
    })
})
