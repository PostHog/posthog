import { vi } from 'vitest'

export function createMockKV(): KVNamespace {
    return {
        get: vi.fn(),
        put: vi.fn(),
        delete: vi.fn(),
        list: vi.fn(),
        getWithMetadata: vi.fn(),
    } as unknown as KVNamespace
}

/** Honours `expiration` and `expirationTtl` against `Date.now()`, so fake timers can expire keys. */
export function createInMemoryKV(): KVNamespace {
    const store = new Map<string, { value: string; expiresAtMs: number | null }>()
    return {
        get: vi.fn((key: string, options?: unknown) => {
            const entry = store.get(key)
            if (entry === undefined || (entry.expiresAtMs !== null && Date.now() >= entry.expiresAtMs)) {
                return Promise.resolve(null)
            }
            return Promise.resolve(options === 'json' ? JSON.parse(entry.value) : entry.value)
        }),
        put: vi.fn((key: string, value: string, options?: KVNamespacePutOptions) => {
            let expiresAtMs: number | null = null
            if (options?.expiration !== undefined) {
                // Cloudflare rejects an expiration less than 60 seconds away.
                if (options.expiration * 1000 - Date.now() < 60_000) {
                    return Promise.reject(new Error('KV put failed: 400 Invalid expiration'))
                }
                expiresAtMs = options.expiration * 1000
            } else if (options?.expirationTtl !== undefined) {
                expiresAtMs = Date.now() + options.expirationTtl * 1000
            }
            store.set(key, { value, expiresAtMs })
            return Promise.resolve(undefined)
        }),
        delete: vi.fn((key: string) => {
            store.delete(key)
            return Promise.resolve(undefined)
        }),
        list: vi.fn(),
        getWithMetadata: vi.fn(),
    } as unknown as KVNamespace
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type AnyFn = (...args: any[]) => any

export function mockKVGet(kv: KVNamespace, impl: AnyFn): void {
    vi.mocked(kv.get as AnyFn).mockImplementation(impl)
}

export function mockKVGetValue(kv: KVNamespace, value: unknown): void {
    vi.mocked(kv.get as AnyFn).mockResolvedValue(value)
}
