import { isDependencyError } from '../kafka/error-handling'

/**
 * Like Promise.all, but rejects only once every promise settled, so no promise records a side
 * effect after a caller discards the side effects of the failed call.
 */
export async function settleAll<T extends readonly unknown[]>(promises: {
    readonly [K in keyof T]: Promise<T[K]>
}): Promise<T> {
    const settled = await Promise.allSettled(promises as readonly Promise<unknown>[])
    const failures = settled.flatMap((result) => (result.status === 'rejected' ? [result.reason] : []))
    if (failures.length > 0) {
        throw failureToThrow(failures)
    }
    return settled.map((result) => (result as PromiseFulfilledResult<unknown>).value) as unknown as T
}

/**
 * A failure that is not a dependency error wins, so a bug stops a consumer that would otherwise
 * hold the batch and retry it while the dependency recovers.
 */
export function failureToThrow(failures: unknown[]): unknown {
    const bug = failures.findIndex((failure) => !isDependencyError(failure))
    return failures[bug === -1 ? 0 : bug]
}
