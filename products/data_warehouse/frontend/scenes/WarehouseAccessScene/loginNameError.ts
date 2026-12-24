const LOGIN_NAME_PATTERN = /^[A-Za-z0-9_][A-Za-z0-9_-]{0,62}$/

/** Why a new login name cannot be used, or null when it can. An empty name returns null: the form just keeps Create disabled. */
export function loginNameError(name: string): string | null {
    if (name === '') {
        return null
    }
    const lower = name.toLowerCase()
    if (lower === 'root' || lower === 'full_access' || lower.startsWith('posthog_')) {
        return 'This name is reserved. Choose another name.'
    }
    if (!LOGIN_NAME_PATTERN.test(name)) {
        return 'Use letters, numbers, underscores and hyphens, up to 63 characters. Start with a letter, number or underscore.'
    }
    return null
}
