// Keys under this prefix hold data of the signed-in account. Logout removes them, and so does a load of a different
// user, which covers expired sessions and the end of an impersonation. Do not rename the prefix: stored entries of
// earlier sessions would survive.
const LOGOUT_SCOPED_PREFIX = 'logout-scoped:'
const OWNER_KEY = `${LOGOUT_SCOPED_PREFIX}owner`

export function readLogoutScoped<T>(key: string): T | null {
    try {
        const raw = window.localStorage.getItem(LOGOUT_SCOPED_PREFIX + key)
        return raw === null ? null : (JSON.parse(raw) as T)
    } catch {
        return null
    }
}

export function writeLogoutScoped(key: string, value: unknown): void {
    try {
        window.localStorage.setItem(LOGOUT_SCOPED_PREFIX + key, JSON.stringify(value))
    } catch {
        // A full or disabled storage only loses the cached copy.
    }
}

export function clearLogoutScopedStorage(): void {
    try {
        const storage = window.localStorage
        for (let index = storage.length - 1; index >= 0; index--) {
            const key = storage.key(index)
            if (key?.startsWith(LOGOUT_SCOPED_PREFIX)) {
                storage.removeItem(key)
            }
        }
    } catch {
        // Disabled storage must not prevent logout.
    }
}

export function claimLogoutScopedStorage(userUuid: string): void {
    try {
        if (window.localStorage.getItem(OWNER_KEY) !== userUuid) {
            clearLogoutScopedStorage()
            window.localStorage.setItem(OWNER_KEY, userUuid)
        }
    } catch {
        // Disabled storage holds nothing to protect.
    }
}
