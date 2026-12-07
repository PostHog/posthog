/**
 * A storage engine for `kea-localstorage` that never throws.
 *
 * When localStorage is full (`QuotaExceededError`) or unavailable, writes fall back to an in-memory map, so persisted
 * reducers keep working for the current page load and only lose their saved value afterwards.
 */
export function createSafeStorageEngine(getStorage: () => Storage = () => window.localStorage): Storage {
    const memory = new Map<string, string>()

    const read = (key: string): string | undefined => {
        if (memory.has(key)) {
            return memory.get(key)
        }
        try {
            return getStorage().getItem(key) ?? undefined
        } catch {
            return undefined
        }
    }

    const write = (key: string, value: unknown): void => {
        const stringValue = String(value)
        try {
            getStorage().setItem(key, stringValue)
            memory.delete(key)
        } catch {
            memory.set(key, stringValue)
        }
    }

    return new Proxy({} as Storage, {
        get: (_target, key) => (typeof key === 'string' ? read(key) : undefined),
        set: (_target, key, value) => {
            if (typeof key === 'string') {
                write(key, value)
            }
            return true
        },
    })
}
