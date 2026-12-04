/**
 * Like Promise.all, but rejects only once every promise settled, so no promise records a side
 * effect after a caller discards the side effects of the failed call.
 */
export async function settleAll<T>(promises: Promise<T>[]): Promise<T[]> {
    const settled = await Promise.allSettled(promises)
    const values: T[] = []
    for (const result of settled) {
        if (result.status === 'rejected') {
            throw result.reason
        }
        values.push(result.value)
    }
    return values
}
