export abstract class ScopedCache<T extends Record<string, any>> {
    constructor(readonly scope: string) {}

    abstract get<K extends keyof T>(key: K): Promise<T[K] | undefined>
    abstract set<K extends keyof T>(key: K, value: T[K]): Promise<void>
    abstract setIfAbsent<K extends keyof T>(key: K, value: T[K]): Promise<boolean>
    abstract delete<K extends keyof T>(key: K): Promise<void>
    abstract clear(): Promise<void>

    /** A cache without expiry keeps every key, so it has nothing to renew. */
    async refreshTtl<K extends keyof T>(_keys: K[]): Promise<void> {}

    async setMany(entries: Partial<{ [K in keyof T]: T[K] }>): Promise<void> {
        const promises: Promise<void>[] = []
        for (const key of Object.keys(entries) as (keyof T)[]) {
            const value = entries[key]
            if (value !== undefined) {
                promises.push(this.set(key, value as T[typeof key]))
            }
        }
        await Promise.all(promises)
    }
}
