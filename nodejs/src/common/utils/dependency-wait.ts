import { AsyncLocalStorage } from 'async_hooks'

/**
 * The waits on a dependency, such as a database read, that one unit of work has in flight. A
 * consumer reads it to tell a loop that waits on a slow dependency from a loop that is stuck.
 */
export class DependencyWaits {
    private active = new Set<{ since: number }>()

    public async track<T>(promise: Promise<T>): Promise<T> {
        const wait = { since: Date.now() }
        this.active.add(wait)
        try {
            return await promise
        } finally {
            this.active.delete(wait)
        }
    }

    public run<T>(fn: () => T): T {
        return storage.run(this, fn)
    }

    public waitingSince(): number | undefined {
        let oldest: number | undefined
        for (const wait of this.active) {
            oldest = oldest === undefined ? wait.since : Math.min(oldest, wait.since)
        }
        return oldest
    }
}

const storage = new AsyncLocalStorage<DependencyWaits>()

/** Awaits a dependency, and counts the wait for the unit of work that runs this call, if any. */
export function awaitDependency<T>(promise: Promise<T>): Promise<T> {
    return storage.getStore()?.track(promise) ?? promise
}
