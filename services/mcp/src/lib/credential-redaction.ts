import { assignKey, isRecord } from '@/lib/plain-object'

export const REDACTED_VALUE = '[REDACTED]'
const MAX_ENCODING_LAYERS = 8
const CREDENTIAL_NAME_FRAGMENTS = [
    'apikey',
    'token',
    'secret',
    'password',
    'passwd',
    'passphrase',
    'credential',
    'signature',
    'privatekey',
    'accountkey',
    'sharedaccesskey',
]
// Suffixes catch namespaced headers such as `http.request.header.authorization` and `set-cookie`.
const CREDENTIAL_NAME_SUFFIXES = ['authorization', 'cookie', 'cookies']
const CREDENTIAL_NAMES = new Set(['key', 'pwd', 'auth', 'sig', 'code', 'jwt', 'session', 'sessionid'])

// Receives a name lowercased with every non-alphanumeric character removed, for example `accesstoken`.
export type CredentialNameRule = (name: string) => boolean

export const isLogCredentialName: CredentialNameRule = (name) =>
    CREDENTIAL_NAMES.has(name) ||
    CREDENTIAL_NAME_FRAGMENTS.some((part) => name.includes(part)) ||
    CREDENTIAL_NAME_SUFFIXES.some((suffix) => name.endsWith(suffix))

// Span attributes such as `session.id` carry PostHog session IDs, which link traces to replays and are not secret. Apply
// it to field names only: in text, `sessionid=` is usually a framework session cookie.
export const isSpanCredentialName: CredentialNameRule = (name) => name !== 'sessionid' && isLogCredentialName(name)

const NAME_PREFIX_PATTERN = /[?&;\s{,("'\\]/
const NAME_CHAR_PATTERN = /[A-Za-z0-9_%.[\]-]/
const WHITESPACE_PATTERN = /\s/
const EQUALS_VALUE_PATTERN = /(?:\\(?!["'])|[^&;\s"'\\#<>])+/y
const COLON_VALUE_PATTERN = /[^\r\n,}\]]+/y
// `\` escapes any character except these, matching `.` in a regex without the `s` flag.
const LINE_TERMINATORS = new Set(['\n', '\r', '\u2028', '\u2029'])
const URL_SCHEME_CHAR_PATTERN = /[a-z\d+.-]/i
const URL_USER_INFO_PATTERN = /[^\s/"'<>\\]*/y
// Project tokens (phc_) are public; these prefixes identify private tokens in posthog/models/utils.py.
const POSTHOG_TOKEN_PATTERN = /\b(?:phx|phs|pha|phr)_([A-Za-z0-9_-]{16,})/g
const BEARER_PATTERN = /\bBearer\s+([^\s"'\\,;}]+)/gi
// The label check is a lookahead because two overlapping repeats around `PRIVATE KEY` backtrack quadratically.
const PRIVATE_KEY_LABEL = '(?=[A-Z0-9 ]*?PRIVATE KEY)[A-Z0-9 ]*-----'
export const PRIVATE_KEY_HEADER_PATTERN = new RegExp(`-----BEGIN ${PRIVATE_KEY_LABEL}`, 'g')
export const PRIVATE_KEY_FOOTER_PATTERN = new RegExp(`-----END ${PRIVATE_KEY_LABEL}`, 'g')
// The body runs to the end of the string when the footer is absent, so a key cut off mid-string stays masked.
const PRIVATE_KEY_PATTERN = new RegExp(
    `(${PRIVATE_KEY_HEADER_PATTERN.source})([\\s\\S]*?)(?:${PRIVATE_KEY_FOOTER_PATTERN.source}|$)`,
    'g'
)
// Classic, OAuth, user-to-server, server-to-server, refresh and fine-grained GitHub tokens.
const GITHUB_TOKEN_PATTERN = /\b(?:gh[pousr]|github_pat)_([A-Za-z0-9_]{36,})/g
const FLAG_VALUE_PATTERN =
    /(?<=^|\s)--([A-Za-z0-9_-]*(?:password|passwd|token|secret|api[_-]?key))\s+(?!-)("[^"]*"|'[^']*'|[^\s"']+)/gi
const USER_PASSWORD_FLAG_PATTERN = /(?<=^|\s)(?:-u|--user)(?:\s+|=)?(["']?)([^\s:"']+):([^\s"']+)\1/g
const ESCAPE_PATTERN = /%([0-9a-f]{2})|\\u([0-9a-f]{4})|\\(["'\\/])/gi

function decodeEscape(
    _match: string,
    percent: string | undefined,
    unicode: string | undefined,
    escaped: string
): string {
    return percent || unicode ? String.fromCharCode(Number.parseInt(percent || unicode!, 16)) : escaped
}

// Returns null when the text has more than MAX_ENCODING_LAYERS layers of encoding.
export function decodeEscapes(text: string): string | null {
    let decoded = text
    let layers = 0
    for (;;) {
        const next = decoded.replace(ESCAPE_PATTERN, decodeEscape)
        if (next === decoded) {
            return decoded
        }
        if (++layers > MAX_ENCODING_LAYERS) {
            return null
        }
        decoded = next
    }
}

export function isCredentialName(name: string, rule: CredentialNameRule = isLogCredentialName): boolean {
    const decoded = decodeEscapes(name)
    return decoded === null || rule(decoded.toLowerCase().replace(/[^a-z0-9]/g, ''))
}

// Normalized names ending in these, such as `gen_ai.usage.input_tokens`, are LLM usage counts, not credentials.
const TOKEN_COUNT_NAME_PATTERN = /(?:input|output|prompt|completion|total|max|num|cached|reasoning)tokens$/
// Span attribute values arrive as strings, so a digit string counts as an integer too.
function isTokenCount(name: string, value: unknown): boolean {
    const isInteger = Number.isSafeInteger(value)
        ? (value as number) >= 0
        : typeof value === 'string' && /^\d+$/.test(value)
    const decoded = isInteger ? decodeEscapes(name) : null
    return decoded !== null && TOKEN_COUNT_NAME_PATTERN.test(decoded.toLowerCase().replace(/[^a-z0-9]/g, ''))
}

export function isCredentialField(
    name: string,
    value: unknown,
    rule: CredentialNameRule = isLogCredentialName
): boolean {
    return isCredentialName(name, rule) && !isTokenCount(name, value)
}

interface RedactionRange {
    start: number
    end: number
}

type StringEnd = (start: number) => number

// A regex scan from every opening quote is quadratic on escaped JSON: no `\"` closes a string, so each scan runs to the
// end of the text. One backward pass per quote character finds every closing quote in linear time.
function stringEnds(text: string): StringEnd {
    const closing = new Map<string, Int32Array>()
    return (start) => {
        const quote = text[start]!
        let indexes = closing.get(quote)
        if (!indexes) {
            // indexes[i] is the closing quote for string content that starts at i.
            indexes = new Int32Array(text.length + 2).fill(-1)
            for (let i = text.length - 1; i >= 0; i--) {
                const char = text[i]!
                if (char === quote) {
                    indexes[i] = i
                } else if (char !== '\\') {
                    indexes[i] = indexes[i + 1]!
                } else if (i + 1 < text.length && !LINE_TERMINATORS.has(text[i + 1]!)) {
                    indexes[i] = indexes[i + 2]!
                }
            }
            closing.set(quote, indexes)
        }
        const end = indexes[start + 1]!
        return end < 0 ? -1 : end + 1
    }
}

type ContainerEnd = (start: number) => number

// Scanning from each opening bracket is quadratic on nested containers. higher[i] is where the scan from i first rises
// above its depth at i, and scans that meet share it, so one backward pass finds every container end.
function containerEnds(text: string, stringEnd: StringEnd): ContainerEnd {
    let higher: Int32Array | undefined
    return (start) => {
        if (!higher) {
            higher = new Int32Array(text.length + 1).fill(-1)
            for (let i = text.length - 1; i >= 0; i--) {
                const char = text[i]!
                const quoteEnd = char === '"' || char === "'" ? stringEnd(i) : -1
                const next = quoteEnd >= 0 ? quoteEnd : i + 1
                if (char === '}' || char === ']') {
                    higher[i] = next
                } else if (char === '{' || char === '[') {
                    const level = higher[next]!
                    higher[i] = level < 0 ? -1 : higher[level]!
                } else {
                    higher[i] = higher[next]!
                }
            }
        }
        const end = higher[start + 1]!
        return end < 0 ? text.length : end
    }
}

interface Assignment {
    name: string
    operator: string
    valueStart: number
}

type WhitespaceEnd = (index: number) => number

// Many quoted names can close at the same quote, so whitespace ends come from one backward pass.
function whitespaceEnds(text: string): WhitespaceEnd {
    let ends: Int32Array | undefined
    return (index) => {
        if (!ends) {
            ends = new Int32Array(text.length + 1)
            ends[text.length] = text.length
            for (let i = text.length - 1; i >= 0; i--) {
                ends[i] = WHITESPACE_PATTERN.test(text[i]!) ? ends[i + 1]! : i
            }
        }
        return ends[index]!
    }
}

function assignmentAt(
    text: string,
    start: number,
    stringEnd: StringEnd,
    whitespaceEnd: WhitespaceEnd
): Assignment | null {
    let name: string
    let nameEnd: number
    if (text[start] === '"' || text[start] === "'") {
        nameEnd = stringEnd(start)
        if (nameEnd < 0) {
            return null
        }
        name = text.slice(start + 1, nameEnd - 1)
    } else {
        nameEnd = start
        while (nameEnd < text.length && NAME_CHAR_PATTERN.test(text[nameEnd]!)) {
            nameEnd++
        }
        if (nameEnd === start) {
            return null
        }
        name = text.slice(start, nameEnd)
    }
    const operatorIndex = whitespaceEnd(nameEnd)
    const operator = text[operatorIndex]
    if (operator !== '=' && operator !== ':') {
        return null
    }
    return { name, operator, valueStart: whitespaceEnd(operatorIndex + 1) }
}

function* findAssignments(text: string, stringEnd: StringEnd): Generator<Assignment> {
    const whitespaceEnd = whitespaceEnds(text)
    let index = 0
    while (index < text.length) {
        const assignment =
            index === 0 || NAME_PREFIX_PATTERN.test(text[index - 1]!)
                ? assignmentAt(text, index, stringEnd, whitespaceEnd)
                : null
        if (assignment) {
            yield assignment
            index = assignment.valueStart
        } else {
            index++
        }
    }
}

// Same matches as `/\b[a-z][a-z\d+.-]*:\/\/[^\s/"'<>\\]*@/gi`, which retries the scheme at every word boundary of a run
// like `a.a.a` and is quadratic. Each run is walked once here, from the `://` that ends it.
function* findUrlUserInfo(text: string): Generator<{ userInfoStart: number; end: number }> {
    let previousEnd = 0
    for (let colon = text.indexOf('://'); colon >= 0; colon = text.indexOf('://', colon + 1)) {
        const userInfoStart = colon + 3
        URL_USER_INFO_PATTERN.lastIndex = userInfoStart
        const end = userInfoStart + URL_USER_INFO_PATTERN.exec(text)![0].lastIndexOf('@')
        if (end < userInfoStart) {
            continue
        }
        let schemeStart = colon
        while (schemeStart > previousEnd && URL_SCHEME_CHAR_PATTERN.test(text[schemeStart - 1]!)) {
            schemeStart--
        }
        for (let start = schemeStart; start < colon; start++) {
            if (/[a-z]/i.test(text[start]!) && (start === 0 || !/\w/.test(text[start - 1]!))) {
                yield { userInfoStart, end }
                previousEnd = end + 1
                break
            }
        }
    }
}

function findCredentialRanges(text: string, rule: CredentialNameRule): RedactionRange[] {
    const ranges: RedactionRange[] = []
    const stringEnd = stringEnds(text)
    const containerEnd = containerEnds(text, stringEnd)
    // A value starting inside the last scanned value for its operator ends where that one does, so it is masked.
    const scannedTo: Record<string, number> = { '=': 0, ':': 0 }
    for (const { name, operator, valueStart: start } of findAssignments(text, stringEnd)) {
        if (!isCredentialName(name, rule)) {
            continue
        }
        const quotedEnd = text[start] === '"' || text[start] === "'" ? stringEnd(start) : -1
        if (quotedEnd >= 0) {
            if (!isTokenCount(name, text.slice(start + 1, quotedEnd - 1))) {
                ranges.push({ start: start + 1, end: quotedEnd - 1 })
            }
        } else if (text[start] === '{' || text[start] === '[') {
            ranges.push({ start, end: containerEnd(start) })
        } else if (text.startsWith(REDACTED_VALUE, start)) {
            ranges.push({ start, end: start + REDACTED_VALUE.length })
        } else if (start >= scannedTo[operator]!) {
            const pattern = operator === '=' ? EQUALS_VALUE_PATTERN : COLON_VALUE_PATTERN
            pattern.lastIndex = start
            const value = pattern.exec(text)?.[0].trimEnd()
            if (value) {
                scannedTo[operator] = pattern.lastIndex
                if (!isTokenCount(name, value)) {
                    ranges.push({ start, end: start + value.length })
                }
            }
        }
    }
    for (const { userInfoStart, end } of findUrlUserInfo(text)) {
        const passwordStart = text.indexOf(':', userInfoStart)
        if (passwordStart >= userInfoStart && passwordStart < end) {
            ranges.push({ start: passwordStart + 1, end })
        }
    }
    for (const match of text.matchAll(PRIVATE_KEY_PATTERN)) {
        if (match[2]) {
            const start = match.index + match[1]!.length
            ranges.push({ start, end: start + match[2].length })
        }
    }
    for (const pattern of [POSTHOG_TOKEN_PATTERN, BEARER_PATTERN, GITHUB_TOKEN_PATTERN, FLAG_VALUE_PATTERN]) {
        for (const match of text.matchAll(pattern)) {
            const end = match.index + match[0].length
            ranges.push({ start: end - match.at(-1)!.length, end })
        }
    }
    for (const match of text.matchAll(USER_PASSWORD_FLAG_PATTERN)) {
        // `-u 1000:1000` is a Docker user and group id, not a credential.
        if (!/^\d+$/.test(match[2]!) || !/^\d+$/.test(match[3]!)) {
            const end = match.index + match[0].length - match[1]!.length
            ranges.push({ start: end - match[3]!.length, end })
        }
    }
    return ranges
}

export function redactCredentialsInText(text: string, rule: CredentialNameRule = isLogCredentialName): string {
    const ranges: RedactionRange[] = []
    let decoded = text
    let offsets = Array.from({ length: text.length + 1 }, (_, index) => index)
    let layers = 0
    for (;;) {
        for (const range of findCredentialRanges(decoded, rule)) {
            ranges.push({ start: offsets[range.start]!, end: offsets[range.end]! })
        }

        // Keep original offsets so decoding reveals nested credentials without rewriting unrelated log content.
        const nextOffsets: number[] = []
        let previous = 0
        const next = decoded.replace(ESCAPE_PATTERN, (match, percent, unicode, escaped, index: number) => {
            for (let i = previous; i <= index; i++) {
                nextOffsets.push(offsets[i]!)
            }
            previous = index + match.length
            return decodeEscape(match, percent, unicode, escaped)
        })
        if (next === decoded) {
            break
        }
        // Bound decoding work on untrusted logs; excessive nesting must not expose credentials.
        if (++layers > MAX_ENCODING_LAYERS) {
            return REDACTED_VALUE
        }
        for (let i = previous; i < offsets.length; i++) {
            nextOffsets.push(offsets[i]!)
        }
        decoded = next
        offsets = nextOffsets
    }

    const merged: RedactionRange[] = []
    for (const range of ranges.sort((a, b) => a.start - b.start)) {
        const last = merged.at(-1)
        if (last && range.start <= last.end) {
            last.end = Math.max(last.end, range.end)
        } else {
            merged.push({ ...range })
        }
    }
    let result = ''
    let previous = 0
    for (const { start, end } of merged) {
        result += text.slice(previous, start) + REDACTED_VALUE
        previous = end
    }
    return result + text.slice(previous)
}

// `fieldRule` classifies object keys and `rule` scans text.
export function redactCredentials(
    value: unknown,
    rule: CredentialNameRule = isLogCredentialName,
    fieldRule: CredentialNameRule = rule
): unknown {
    if (typeof value === 'string') {
        return redactCredentialsInText(value, rule)
    }
    if (Array.isArray(value)) {
        return value.map((entry) => redactCredentials(entry, rule, fieldRule))
    }
    if (isRecord(value)) {
        const redacted: Record<string, unknown> = {}
        for (const [key, entry] of Object.entries(value)) {
            assignKey(
                redacted,
                redactCredentialsInText(key, rule),
                isCredentialField(key, entry, fieldRule) ? REDACTED_VALUE : redactCredentials(entry, rule, fieldRule)
            )
        }
        return redacted
    }
    return value
}

// A `{ key, value }` pair names its field in `key`, so the pair is classified by that name. Call this only on paths that
// are known to hold pairs. An attribute map can contain an attribute that is literally called `key`, and the generic
// walk in redactCredentials must redact that attribute's value.
export function redactKeyValuePair(pair: unknown, rule: CredentialNameRule = isLogCredentialName): unknown {
    if (!isRecord(pair) || typeof pair.key !== 'string') {
        return redactCredentials(pair, rule)
    }
    const { key, value, ...rest } = pair
    return {
        ...(redactCredentials(rest, rule) as Record<string, unknown>),
        key: redactCredentialsInText(key, rule),
        value: isCredentialField(key, value, rule) ? REDACTED_VALUE : redactCredentials(value, rule),
    }
}
