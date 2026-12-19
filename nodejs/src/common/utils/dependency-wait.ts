import { AsyncLocalStorage } from 'async_hooks'

/** Lets a consumer tell a loop that waits on a slow dependency from a loop that is stuck. */
export class DependencyWaits {
    private active = 0
    private onSettled: (() => void)[] = []

    public async track<T>(promise: Promise<T>): Promise<T> {
        this.active++
        try {
            return await promise
        } finally {
            this.active--
            if (this.active === 0) {
                this.onSettled.splice(0).forEach((resolve) => resolve())
            }
        }
    }

    /** Resolves once every tracked wait has settled, including waits whose caller already gave up on them. */
    public settled(): Promise<void> {
        return this.active === 0 ? Promise.resolve() : new Promise((resolve) => this.onSettled.push(resolve))
    }

    public run<T>(fn: () => T): T {
        return storage.run(this, fn)
    }

    public isWaiting(): boolean {
        return this.active > 0
    }
}

const storage = new AsyncLocalStorage<DependencyWaits>()

export function awaitDependency<T>(promise: Promise<T>): Promise<T> {
    return storage.getStore()?.track(promise) ?? promise
}
