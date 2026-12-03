const REDACTED = '[REDACTED]'
const MAX_DEPTH = 6

const EXPLICIT_NAMES = new Set(
    `token api_key personal_api_key access_token refresh_token id_token client_secret secret password passwd
    signature x-amz-signature x-amz-credential x-amz-security-token x-goog-signature x-goog-credential apikey
    api-key authorization auth_token code_verifier client_assertion subject_token actor_token id_token_hint`.split(
        /\s+/
    )
)
const CREDENTIAL_SUFFIX = /[_.-](?:secret|token|password|passwd|signature|credential|api[_-]?key)$/

const VALUE = /[^\s&#"'<>\\,;]+/y
const SECOND_WORD = /[ \t]+([^\s&#"'<>\\,;]+)/y
const USER_INFO = /\b([A-Za-z][A-Za-z0-9+.-]{0,31}:\\?\/\\?\/)(?:\\[^\s/?#]|[^\s/?#"\\])*@/g
const ASSIGNMENT =
    /(?:%3F|%26|%23|\b)([A-Za-z](?:[\w.-]|%[0-9A-F]{2}){0,48}?)\s*(?:\\?["']\s*)?(?:[:=]|%3D)\s*(?:\\?["']\s*)?((?:bearer|basic|token|digest)\s+)?/gi
const ASSIGNMENT_AT = new RegExp(ASSIGNMENT.source, 'iy')
const SCHEME_WORD = /^(?:bearer|basic|token|digest)$/i
const AMBIGUOUS_ASSIGNMENT = /([?&#;]|%3F|%26|%23)(code|key|sig|auth|appid)(=|%3D)[^\s&#"'<>\\,;]+/gi
const BEARER = /\b(bearer(?:\s+|%20|\+))([A-Za-z0-9._~+/=%-]{16,})/gi
const KEY_PREFIXES =
    /(\b|%[0-9A-Fa-f]{2})(?:ph[sxarhe]_[A-Za-z0-9]+|gh[pousr]_[A-Za-z0-9]+|github_pat_\w+|sk-ant-[\w-]+|sk-[\w-]{16,}|xox[bpa]-[A-Za-z0-9-]+)/g

const decodeOnce = (text: string): string =>
    text.replace(/%([0-9A-Fa-f]{2})/g, (_, hex: string) => String.fromCharCode(parseInt(hex, 16)))

export const isCredentialName = (name: string): boolean => {
    const decoded = decodeOnce(name).toLowerCase()
    return EXPLICIT_NAMES.has(decoded) || CREDENTIAL_SUFFIX.test(decoded)
}

const looksLikeToken = (token: string): boolean => {
    const decoded = decodeOnce(token)
    return /[0-9]/.test(decoded) || (/[a-z]/.test(decoded) && /[A-Z]/.test(decoded.slice(1)))
}

const secondWordEnd = (text: string, from: number): number => {
    SECOND_WORD.lastIndex = from
    const word = SECOND_WORD.exec(text)
    if (!word || SCHEME_WORD.test(word[1])) {
        return from
    }
    ASSIGNMENT_AT.lastIndex = SECOND_WORD.lastIndex - word[1].length
    const assignment = ASSIGNMENT_AT.exec(text)
    return assignment && isCredentialName(assignment[1]) ? from : SECOND_WORD.lastIndex
}

const redactAssignments = (text: string): string => {
    let output = ''
    let last = 0
    ASSIGNMENT.lastIndex = 0
    for (let match = ASSIGNMENT.exec(text); match; match = ASSIGNMENT.exec(text)) {
        const end = match.index + match[0].length
        VALUE.lastIndex = end
        if (!isCredentialName(match[1]) || !VALUE.test(text)) {
            ASSIGNMENT.lastIndex = match.index + 1
            continue
        }
        const isAuthorization = decodeOnce(match[1]).toLowerCase() === 'authorization'
        const keepsScheme = !match[2] || isAuthorization
        const valueEnd = isAuthorization && !match[2] ? secondWordEnd(text, VALUE.lastIndex) : VALUE.lastIndex
        output += text.slice(last, keepsScheme ? end : end - match[2].length) + REDACTED
        last = ASSIGNMENT.lastIndex = valueEnd
    }
    return output + text.slice(last)
}

export const scrubLogText = (text: string): string => {
    if (typeof text !== 'string') {
        return text
    }
    // V8 keeps one regex backtrack entry per character of a match, so a run of several million key characters throws
    // RangeError. The whole text is redacted then, because a logger must not throw and must not write it unscrubbed.
    try {
        return redactAssignments(text.replace(USER_INFO, '$1'))
            .replace(AMBIGUOUS_ASSIGNMENT, `$1$2$3${REDACTED}`)
            .replace(BEARER, (match, scheme: string, token: string) =>
                looksLikeToken(token) ? scheme + REDACTED : match
            )
            .replace(KEY_PREFIXES, `$1${REDACTED}`)
    } catch {
        return REDACTED
    }
}

const ERROR_FIELDS = ['name', 'message', 'stack', 'cause', 'errors'] as const

const walk = (key: string, value: unknown, depth: number, ancestors: WeakSet<object>, serialized = false): unknown => {
    if (depth > MAX_DEPTH || isCredentialName(key)) {
        return REDACTED
    }
    if (typeof value === 'string') {
        return scrubLogText(value)
    }
    if (typeof value === 'function') {
        return undefined
    }
    if (value === null || typeof value !== 'object') {
        return value
    }
    if (ancestors.has(value)) {
        return '[Circular]'
    }
    try {
        const errorLike = typeof (value as { message?: unknown }).message === 'string'
        const pinoSerializesError = depth === 1 && key === 'err' && errorLike
        const toJSON = serialized || pinoSerializesError ? undefined : (value as { toJSON?: unknown }).toJSON
        if (typeof toJSON === 'function') {
            return walk(key, toJSON.call(value, key), depth, ancestors, true)
        }
        ancestors.add(value)
        try {
            if (Array.isArray(value)) {
                return Array.prototype.map.call(value, (item) => walk('', item, depth + 1, ancestors))
            }
            const walked = Object.fromEntries(
                Object.entries(value).map(([name, item]) => [
                    scrubLogText(name),
                    walk(name, item, depth + 1, ancestors),
                ])
            )
            if (errorLike && !serialized) {
                Object.setPrototypeOf(walked, Error.prototype)
                if (!Object.hasOwn(walked, 'constructor')) {
                    Object.defineProperty(walked, 'constructor', { value: value.constructor, configurable: true })
                }
                for (const name of ERROR_FIELDS) {
                    if (name in value && !Object.hasOwn(walked, name)) {
                        Object.defineProperty(walked, name, {
                            value: walk(name, (value as Record<string, unknown>)[name], depth + 1, ancestors),
                            writable: true,
                            configurable: true,
                        })
                    }
                }
            }
            return walked
        } finally {
            ancestors.delete(value)
        }
    } catch {
        return REDACTED
    }
}

export const scrubLogFields = (fields: object): Record<string, unknown> => {
    try {
        const walked = walk('', { ...fields }, 0, new WeakSet(), true)
        return walked !== null && typeof walked === 'object' ? (walked as Record<string, unknown>) : {}
    } catch {
        return {}
    }
}
