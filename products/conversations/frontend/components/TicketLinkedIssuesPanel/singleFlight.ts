/**
 * Wraps a submit handler so a second call while the first is pending gets the same promise.
 * LemonDialog forms submit on every Enter press, even while a submit is in flight.
 */
export function singleFlight<A extends unknown[]>(
    submit: (...args: A) => Promise<void>
): (...args: A) => Promise<void> {
    let inFlight: Promise<void> | null = null
    return (...args: A) => {
        inFlight ??= submit(...args).finally(() => {
            inFlight = null
        })
        return inFlight
    }
}
