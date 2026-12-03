export function hogsStorageKey(kind: 'localStorage' | 'sessionStorage', key: string): string {
    try {
        const storage = window[kind]
        const oldKey = key.replace(/(^|__)hogs\./, '$1meep.')
        const existing = oldKey === key ? null : storage.getItem(oldKey)
        if (existing !== null) {
            if (storage.getItem(key) === null) {
                storage.setItem(key, existing)
            }
            storage.removeItem(oldKey)
        }
    } catch {
        // Storage can be disabled or full. Keep the old value available for the next attempt.
    }
    return key
}
