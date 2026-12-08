import { readFileSync } from 'fs'
import path from 'path'

const REDACTED = '[REDACTED]'
const MAX_DEPTH = 6

const escapeRegExp = (text: string): string => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')

type CredentialKind = 'name' | 'suffix' | 'param' | 'prefix'

const readCredentials = (): Record<CredentialKind, string[][]> => {
    const credentials: Record<CredentialKind, string[][]> = { name: [], suffix: [], param: [], prefix: [] }
    const file = path.join(__dirname, '../../../../common/log-scrubbing/credentials.txt')
    for (const line of readFileSync(file, 'utf8').split('\n')) {
        const [kind, ...values] = line.trim().split(/\s+/)
        if (kind && !kind.startsWith('#')) {
            credentials[kind as CredentialKind].push(values)
        }
    }
    return credentials
}

const CREDENTIALS = readCredentials()
const EXPLICIT_NAMES = new Set(CREDENTIALS.name.map(([name]) => name))
const CREDENTIAL_SUFFIX = new RegExp(
    `[_.-](?:${CREDENTIALS.suffix.map(([suffix]) => escapeRegExp(suffix)).join('|')})$`
)
const KEY_LENGTHS = new Map(
    CREDENTIALS.prefix.map(([prefix, length]) => {
        // A prefix with no usable length would match no key, so a bad line stops the service at startup instead.
        if (!/^[1-9][0-9]*$/.test(length ?? '')) {
            throw new Error(`credentials.txt: prefix ${prefix} needs a positive length`)
        }
        return [prefix, Number(length)]
    })
)
// The longest prefix comes first, so `sk-ant-` is tried before `sk-`.
const KEY_PREFIXES = new RegExp(
    `(\\b|%[0-9A-Fa-f]{2})(${[...KEY_LENGTHS.keys()]
        .sort((a, b) => b.length - a.length)
        .map(escapeRegExp)
        .join('|')})([A-Za-z0-9_-]+(?:\\.\\.?[A-Za-z0-9_-]+)*)`,
    'g'
)
// A URL may percent-encode any letter of a parameter name, in either case, so each letter also matches its escapes.
const percentEscape = (char: string): string => `%${char.charCodeAt(0).toString(16).padStart(2, '0')}`
const encodableName = (name: string): string =>
    Array.from(
        name,
        (char) => `(?:${escapeRegExp(char)}|${percentEscape(char.toLowerCase())}|${percentEscape(char.toUpperCase())})`
    ).join('')
const AMBIGUOUS_ASSIGNMENT = new RegExp(
    `([?&#;]|%3F|%26|%23)(${CREDENTIALS.param.map(([param]) => encodableName(param)).join('|')})(=|%3D)[^\\s&#"'<>\\\\,;]+`,
    'gi'
)

const VALUE = /[^\s&#"'<>\\,;]+/y
const SECOND_WORD = /[ \t]+([^\s&#"'<>\\,;]+)/y
// Each run pattern starts only where no run character comes before it, and takes the whole run at once. A pattern
// that could start at every `.` or `-` inside a run would read up to 49 characters from each of them, so a crafted
// `a.a.a.` URL would cost 49 reads per character.
const SCHEME_RUN = /(?<![A-Za-z0-9+.-])(?=([A-Za-z0-9+.-]+))\1:\\?\/\\?\//g
const USER_INFO = /(?:\\[^\s/?#]|[^\s/?#"\\])*@/y
const NAME_RUN = /(?<![\w.-])(?=((?:[\w.-]|%(?!3D)[0-9A-F]{2})+))\1/gi
const SEPARATOR = /\s*(?:[bB]?\\?["']\s*)?(?:[:=]|%3D)\s*(?:[bB]?\\?["']\s*)?((?:bearer|basic|token|digest)\s+)?/iy
const ASSIGNMENT_AT =
    /(?:%3F|%26|%23|\b)([A-Za-z](?:[\w.-]|%[0-9A-F]{2}){0,48}?)\s*(?:[bB]?\\?["']\s*)?(?:[:=]|%3D)\s*(?:[bB]?\\?["']\s*)?((?:bearer|basic|token|digest)\s+)?/iy
const NAME_PREFIX = /^%(?:3F|26|23)$/i
const MAX_SCHEME_LENGTH = 32
const MAX_NAME_UNITS = 49
const SCHEME_WORD = /^(?:bearer|basic|token|digest)$/i
const FIELD_START = /^\s+[\w.-]+[:=]/
const FIELD_NAME = /^([A-Za-z0-9_.-]{1,48})[:=]/
const QUOTE_GAP = /["']\s+$/
const BEARER = /\b(bearer(?:\s+|%20|\+))([A-Za-z0-9._~+/=%-]{16,})/gi
const SCHEMED_NAME = /^(?:proxy-)?authorization$/
const COOKIE_NAME = /^(?:set-)?cookie$/
// A header holds several cookies, so the rest of the first value and the pairs after it go too. A cookie value takes
// any character RFC 6265 allows. A `'` before a space, punctuation, a field name or the end closes a quoted log string.
const COOKIE_UNQUOTED = String.raw`(?:[^\s;,"'\\]|'(?![\s,;:)\]}]|$|[^\s\w;,"']{0,8}[A-Za-z][\w.-]{0,47}:\s))*`
const QUOTED_COOKIE_UNQUOTED = String.raw`(?:[^\s;,"'\\]|'(?![\s,;:)\]}]|$|[^\s\w;,"']{1,8}[A-Za-z][\w.-]{0,47}:|[A-Za-z][\w.-]{0,47}:\s))*`
// A quoted value can hold spaces and Django's escapes, as in `"Acme\054 Inc."`.
const COOKIE_QUOTED = String.raw`(?:"[^"\\;,\r\n]*(?:\\(?:[0-7]{3}|["\\])[^"\\;,\r\n]*)*"(?![^\s;,"'\\])|\\"[^"\\;,\r\n]*\\"(?![^\s;,"'\\])|(?:"[^"\s;,\\]*"|\\"[^"\s;,\\]*\\")(?=[A-Za-z0-9_.-]*(?:[;,]|$|\s(?!\s*[:=])))|\\?"(?=[^\s;,"'\\]))`
const cookieRest = (unquoted: string): RegExp =>
    new RegExp(
        String.raw`(?:(?<==)${COOKIE_QUOTED})?${unquoted}(?:(?:;[ \t]*)+[^\s;=,"'<>\\]+=${COOKIE_QUOTED}?${unquoted})*`,
        'y'
    )
const COOKIE_REST = cookieRest(COOKIE_UNQUOTED)
const QUOTED_COOKIE_REST = cookieRest(QUOTED_COOKIE_UNQUOTED)
const URL_PARAMETER_START = /(?:[?&#;]|%3F|%26|%23)$/i
const URL_SEPARATOR = /=|%3D/i
// A session replay id is a UUID, which on-call needs to find the recording. A Django session key never is.
const REPLAY_SESSION_ID = /^[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$/

const decodeOnce = (text: string): string =>
    text.replace(/%([0-9A-Fa-f]{2})/g, (_, hex: string) => String.fromCharCode(parseInt(hex, 16)))

export const isCredentialName = (name: string): boolean => {
    const decoded = decodeOnce(name).toLowerCase()
    return EXPLICIT_NAMES.has(decoded) || CREDENTIAL_SUFFIX.test(decoded)
}

const LONGEST_EXPLICIT_NAME = Math.max(...Array.from(EXPLICIT_NAMES, (name) => name.length))
const isWordChar = (char: string | undefined): boolean => char !== undefined && /\w/.test(char)

const removeUserInfo = (text: string): string => {
    let output = ''
    let last = 0
    SCHEME_RUN.lastIndex = 0
    for (let run = SCHEME_RUN.exec(text); run; run = SCHEME_RUN.exec(text)) {
        const schemeEnd = SCHEME_RUN.lastIndex
        const runEnd = run.index + run[1].length
        let hasScheme = false
        for (let start = Math.max(run.index, runEnd - MAX_SCHEME_LENGTH); start < runEnd && !hasScheme; start++) {
            hasScheme = /[A-Za-z]/.test(text[start]) && !isWordChar(text[start - 1])
        }
        USER_INFO.lastIndex = schemeEnd
        if (hasScheme && USER_INFO.test(text)) {
            output += text.slice(last, schemeEnd)
            last = SCHEME_RUN.lastIndex = USER_INFO.lastIndex
        }
    }
    return output + text.slice(last)
}

/**
 * Returns where the credential name that ends at `runEnd` starts, or -1. A name starts with a letter after a word
 * boundary or after an escaped `?`, `&` or `#`, and holds at most 49 units, an escape counting as one. The leftmost
 * credential name wins. A later name is a suffix of the leftmost one, so it can only differ from it by being an
 * explicit name, which decodes to one character per unit.
 */
const credentialNameStart = (text: string, runStart: number, runEnd: number): number => {
    const units: number[] = []
    for (let index = runStart; index < runEnd; index += text[index] === '%' ? 3 : 1) {
        units.push(index)
    }
    let checkedFirst = false
    for (let unit = Math.max(0, units.length - MAX_NAME_UNITS); unit < units.length; unit++) {
        const start = units[unit]
        const previous = unit > 0 ? text.slice(units[unit - 1], start) : ''
        const startsName =
            /[A-Za-z]/.test(text[start]) &&
            (unit === 0 || previous === '.' || previous === '-' || NAME_PREFIX.test(previous))
        if (!startsName || (checkedFirst && units.length - unit > LONGEST_EXPLICIT_NAME)) {
            continue
        }
        checkedFirst = true
        if (isCredentialName(text.slice(start, runEnd))) {
            return start
        }
    }
    return -1
}

const looksLikeToken = (token: string): boolean => {
    const decoded = decodeOnce(token)
    return /[0-9]/.test(decoded) || (/[a-z]/.test(decoded) && /[A-Z]/.test(decoded.slice(1)))
}

const secondWordEnd = (text: string, valueStart: number, from: number): number => {
    if (text.startsWith(REDACTED, valueStart) && from - valueStart === REDACTED.length) {
        return from
    }
    SECOND_WORD.lastIndex = from
    const word = SECOND_WORD.exec(text)
    if (!word || SCHEME_WORD.test(word[1])) {
        return from
    }
    ASSIGNMENT_AT.lastIndex = SECOND_WORD.lastIndex - word[1].length
    const assignment = ASSIGNMENT_AT.exec(text)
    return assignment && isCredentialName(assignment[1]) ? from : SECOND_WORD.lastIndex
}

const QUOTE_FIELD =
    /(?:(?<==)(?:"[^"\s;,\\]*"|\\"[^"\s;,\\]*\\")|(?<=[\s=:])\[REDACTED\])(')[^\s\w;,"']{0,8}([A-Za-z][\w.-]{0,47})[ \t]*:/g

// Returns where the field and its quote start. The scan stops there, so later cookies reuse the result.
const opensCookieValue = (text: string, quote: number): boolean => {
    let name = quote - 1
    while (name > 0 && !/[\s;=,"'<>\\]/.test(text[name - 1])) {
        name--
    }
    if (name === quote - 1) {
        return false
    }
    const before = text.slice(Math.max(0, name - 3), name)
    return !/=\\?"$/.test(before)
}

const nextCredentialQuote = (text: string, start: number): [number, number] => {
    QUOTE_FIELD.lastIndex = start
    for (let field = QUOTE_FIELD.exec(text); field; field = QUOTE_FIELD.exec(text)) {
        if (isCredentialName(field[2]) && (field[0][0] === '[' || opensCookieValue(text, field.index))) {
            return [field.index, field.index + field[0].lastIndexOf("'")]
        }
    }
    return [text.length, text.length]
}

const cookieEnd = (
    text: string,
    valueStart: number,
    from: number,
    rewind: boolean,
    quoted: boolean,
    quote: number
): [number, number] => {
    const rest = quoted ? QUOTED_COOKIE_REST : COOKIE_REST
    const base = quote < text.length ? valueStart - 1 : 0
    const window = quote < text.length ? text.slice(base, quote + 128) : text
    rest.lastIndex = from - base
    rest.test(window)
    const end = Math.min(base + rest.lastIndex, quote)
    return [(rewind ? openPairStart(text, valueStart, end) : null) ?? end, end]
}

// A space cuts `authorization=Basic <credential>` or a quoted value short, so the assignment scan reads that pair again.
const openPairStart = (text: string, valueStart: number, end: number): number | null => {
    if (!/\s/.test(text[end] ?? '')) {
        return null
    }
    let separator = end - 1
    while (separator >= valueStart && text[separator] !== ';') {
        separator--
    }
    const assigned = separator < valueStart && text[valueStart - 1] === '='
    let nameStart = separator < valueStart ? valueStart : separator + 1
    while (text[nameStart] === ' ' || text[nameStart] === '\t') {
        nameStart++
    }
    let equals = assigned ? valueStart - 1 : nameStart
    while (equals < end && text[equals] !== '=') {
        equals++
    }
    if (equals >= end) {
        return null
    }
    const value = text.slice(equals + 1, end)
    const name = decodeOnce(text.slice(nameStart, equals)).toLowerCase()
    const openQuote = /^["'\\]/.test(value) && !value.replace(/^\\+/, '').slice(1).includes('"')
    if (
        value &&
        value !== REDACTED &&
        !openQuote &&
        !(SCHEME_WORD.test(value) && !FIELD_START.test(text.slice(end, end + 256))) &&
        !SCHEMED_NAME.test(name)
    ) {
        return null
    }
    if (separator < valueStart) {
        return valueStart
    }
    let start = separator
    while (start > valueStart && '; \t'.includes(text[start - 1])) {
        start--
    }
    return start
}

// In a URL, a `;` after the value starts the next parameter, not another cookie. A header name takes `:` instead.
const isUrlParameter = (text: string, start: number, runEnd: number, end: number): boolean =>
    URL_PARAMETER_START.test(text.slice(Math.max(0, start - 3), start)) && URL_SEPARATOR.test(text.slice(runEnd, end))

const redactAssignments = (text: string): string => {
    let output = ''
    let last = 0
    let rewoundEnd = 0
    let cut: [number, number] = [-1, -1]
    NAME_RUN.lastIndex = 0
    for (let run = NAME_RUN.exec(text); run; run = NAME_RUN.exec(text)) {
        const runEnd = NAME_RUN.lastIndex
        SEPARATOR.lastIndex = runEnd
        const separator = SEPARATOR.exec(text)
        if (!separator) {
            continue
        }
        const end = SEPARATOR.lastIndex
        // The name is checked before the value is read. A value runs to the next space, so reading it after every
        // noncredential `name:` would read the same text again for each name in it.
        const start = credentialNameStart(text, run.index, runEnd)
        VALUE.lastIndex = end
        if (start < 0 || !VALUE.test(text)) {
            continue
        }
        const name = decodeOnce(text.slice(start, runEnd)).toLowerCase()
        const field = FIELD_NAME.exec(text.slice(end, VALUE.lastIndex))
        if (!COOKIE_NAME.test(name) && QUOTE_GAP.test(separator[0]) && field && isCredentialName(field[1])) {
            continue
        }
        // A sentence can end right after the id, so trailing punctuation does not count against it.
        if (name === 'sessionid' && REPLAY_SESSION_ID.test(text.slice(end, VALUE.lastIndex).replace(/[.:)\]]+$/, ''))) {
            continue
        }
        const scheme = separator[1]
        const isAuthorization = SCHEMED_NAME.test(name)
        const keepsScheme = !scheme || isAuthorization
        let valueEnd = VALUE.lastIndex
        if (isAuthorization && !scheme) {
            valueEnd = secondWordEnd(text, end, VALUE.lastIndex)
        } else if (COOKIE_NAME.test(name) && !isUrlParameter(text, start, runEnd, end)) {
            // A rewound span is not read again for each `cookie` inside it, so the scan stays linear.
            if (cut[0] < end) {
                cut = nextCredentialQuote(text, end)
            }
            const [cookieValueEnd, scanned] = cookieEnd(
                text,
                end,
                VALUE.lastIndex,
                end >= rewoundEnd,
                text[start - 1] === "'" && text[runEnd] !== "'",
                cut[1]
            )
            if (cookieValueEnd < scanned) {
                rewoundEnd = scanned
            }
            valueEnd = cookieValueEnd
        }
        if (valueEnd === end) {
            continue
        }
        output += text.slice(last, keepsScheme ? end : end - scheme.length) + REDACTED
        last = NAME_RUN.lastIndex = valueEnd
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
        return redactAssignments(removeUserInfo(text))
            .replace(AMBIGUOUS_ASSIGNMENT, `$1$2$3${REDACTED}`)
            .replace(BEARER, (match, scheme: string, token: string) =>
                looksLikeToken(token) ? scheme + REDACTED : match
            )
            .replace(KEY_PREFIXES, (match, start: string, prefix: string, key: string) =>
                key.length >= (KEY_LENGTHS.get(prefix) ?? 0) ? start + REDACTED : match
            )
    } catch {
        return REDACTED
    }
}

const hasEnumerableToJSON = (value: object): boolean => {
    for (let level: object | null = value; level; level = Object.getPrototypeOf(level)) {
        const descriptor = Object.getOwnPropertyDescriptor(level, 'toJSON')
        if (descriptor) {
            return descriptor.enumerable === true
        }
    }
    return false
}

const PROJECT_TOKEN_NAMES = new Set(['token', 'api_token'])
// A public project token, or a masked hint of a key, is what on-call reads to find the team behind a log line.
const PUBLIC_TOKEN_FORMS = /^(?:phc_[A-Za-z0-9]+|[A-Za-z0-9_-]{4}\.\.\.[A-Za-z0-9_-]{4}|\*{8})$/

const cannotHoldCredential = (name: string, value: unknown): boolean =>
    typeof value === 'string'
        ? (PROJECT_TOKEN_NAMES.has(name.toLowerCase()) && PUBLIC_TOKEN_FORMS.test(value)) ||
          (name.toLowerCase() === 'sessionid' && REPLAY_SESSION_ID.test(value))
        : value === null || value === undefined || typeof value === 'boolean'

const ERROR_FIELDS = ['name', 'message', 'stack', 'cause', 'errors'] as const

const walk = (key: string, value: unknown, depth: number, ancestors: WeakSet<object>, serialized = false): unknown => {
    if (depth > MAX_DEPTH) {
        return REDACTED
    }
    if (isCredentialName(key)) {
        return cannotHoldCredential(key, value) ? value : REDACTED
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
        // Pino's error serializer copies the enumerable properties of an error, so it keeps a `toJSON` set as a
        // property and drops one defined as a class method.
        const pinoSerializesError = depth === 1 && key === 'err' && errorLike && !hasEnumerableToJSON(value)
        const toJSON = serialized || pinoSerializesError ? undefined : (value as { toJSON?: unknown }).toJSON
        if (typeof toJSON === 'function') {
            // Pino stringifies each top-level field on its own, so their `toJSON` gets an empty key, as from JSON.stringify.
            return walk(key, toJSON.call(value, depth === 1 ? '' : key), depth, ancestors, true)
        }
        ancestors.add(value)
        try {
            if (Array.isArray(value)) {
                // A plain array, because an array's own `map` or `constructor` can be anything a caller set.
                const items: unknown[] = new Array(value.length)
                for (let index = 0; index < value.length; index++) {
                    if (index in value) {
                        items[index] = walk(String(index), value[index], depth + 1, ancestors)
                    }
                }
                return items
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
