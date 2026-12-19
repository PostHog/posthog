import { kea, path, resetContext } from 'kea'
import { localStoragePlugin, persistentReducers } from 'kea-localstorage'

import { createSafeStorageEngine } from './safeStorageEngine'

function fakeStorage({ full = false }: { full?: boolean } = {}): Storage & { data: Record<string, string> } {
    const data: Record<string, string> = {}
    return {
        data,
        getItem: (key: string) => (key in data ? data[key] : null),
        setItem: (key: string, value: string) => {
            if (full) {
                throw new DOMException('The quota has been exceeded.', 'QuotaExceededError')
            }
            data[key] = value
        },
    } as unknown as Storage & { data: Record<string, string> }
}

describe('createSafeStorageEngine', () => {
    it('reads and writes through to the underlying storage', () => {
        const storage = fakeStorage()
        const engine = createSafeStorageEngine(() => storage)

        expect(engine['some.key']).toBeUndefined()
        engine['some.key'] = JSON.stringify({ a: 1 })

        expect(storage.data['some.key']).toEqual('{"a":1}')
        expect(engine['some.key']).toEqual('{"a":1}')
    })

    it('keeps values in memory instead of throwing when the storage is full', () => {
        const engine = createSafeStorageEngine(() => fakeStorage({ full: true }))

        expect(() => {
            engine['some.key'] = '"value"'
        }).not.toThrow()
        expect(engine['some.key']).toEqual('"value"')
    })

    it('does not throw when the storage is unavailable', () => {
        const engine = createSafeStorageEngine(() => {
            throw new Error('SecurityError')
        })

        expect(engine['some.key']).toBeUndefined()
        expect(() => {
            engine['some.key'] = '1'
        }).not.toThrow()
        expect(engine['some.key']).toEqual('1')
    })

    it('lets a persisted kea reducer build and update while the storage is full', () => {
        const storageEngine = createSafeStorageEngine(() => fakeStorage({ full: true }))
        resetContext({ plugins: [localStoragePlugin({ storageEngine })] })
        const logic = kea([
            path(['test', 'safeStorageEngineLogic']),
            persistentReducers({
                pinned: [['a'] as string[], { setPinned: (_: string[], { pinned }: { pinned: string[] }) => pinned }],
            }),
        ])

        expect(() => logic.mount()).not.toThrow()
        expect(logic.values.pinned).toEqual(['a'])
    })
})
