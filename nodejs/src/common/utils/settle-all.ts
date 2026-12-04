import { isDependencyError } from '../kafka/error-handling'

/**
 * Like Promise.all, but rejects only once every promise settled, so no promise records a side
 * effect after a caller discards the side effects of the failed call.
 */
export async function settleAll<T>(promises: Promise<T>[]): Promise<T[]> {
    const settled = await Promise.allSettled(promises)
    const values: T[] = []
    const failures: unknown[] = []
    for (const result of settled) {
        if (result.status === 'rejected') {
            failures.push(result.reason)
        } else {
            values.push(result.value)
        }
    }
    if (failures.length > 0) {
        throw failureToThrow(failures)
    }
    return values
}

/**
 * A failure that is not a dependency error wins, so a bug stops a consumer that would otherwise
 * hold the batch and retry it while the dependency recovers.
 */
export function failureToThrow(failures: unknown[]): unknown {
    const bug = failures.findIndex((failure) => !isDependencyError(failure))
    return failures[bug === -1 ? 0 : bug]
}
