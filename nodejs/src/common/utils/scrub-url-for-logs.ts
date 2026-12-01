const REDACTED = '[REDACTED]'

const CREDENTIAL_QUERY_PARAMS = new Set([
    'token',
    'api_key',
    'personal_api_key',
    'access_token',
    'refresh_token',
    'id_token',
    'client_secret',
    'secret',
    'password',
    'passwd',
    'code',
    'signature',
    'x-amz-signature',
    'x-amz-credential',
    'x-amz-security-token',
    'x-goog-signature',
    'x-goog-credential',
    'sig',
    'key',
    'apikey',
    'api-key',
    'appid',
    'auth',
    'auth_token',
    'code_verifier',
    'client_assertion',
    'subject_token',
    'actor_token',
    'id_token_hint',
])

const CREDENTIAL_NAME_SUFFIX = /[_.-](?:secret|token|password|passwd|signature|credential|api[_-]?key)$/

const SCHEME = /^[\x00-\x20]*([A-Za-z][A-Za-z0-9+.-]*):/
const SCHEME_RELATIVE = /^[\x00-\x20]*(?:[A-Za-z][A-Za-z0-9+.-]*:)?\/\//
const SPECIAL_SCHEMES = new Set(['http', 'https', 'ws', 'wss', 'ftp'])

const START = String.raw`(?:(?<=%[0-9A-Fa-f]{2})|\b)`
const UNDERSCORE = String.raw`(?:_|%5[Ff])`
const HYPHEN = String.raw`(?:-|%2[Dd])`
// An encoded space, tab or line break ends a token, as the raw character would.
const ESCAPE = String.raw`%(?!20|09|0[AaDd])[0-9A-Fa-f]{2}`
// A key continues only through encoded letters, digits, `_` and `-`, so an encoded `/` after it stays.
const KEY_ESCAPE = String.raw`%(?:3[0-9]|[46][1-9A-Fa-f]|[57][0-9Aa]|5[Ff]|2[Dd])`
const body = (chars: string, escape = KEY_ESCAPE): string => String.raw`(?:[${chars}]|${escape})`

const SECRET_SHAPES = new RegExp(
    [
        String.raw`${START}ph[sxarhe]${UNDERSCORE}${body('A-Za-z0-9')}+`,
        String.raw`${START}gh[pousr]${UNDERSCORE}${body('A-Za-z0-9')}+`,
        String.raw`${START}github${UNDERSCORE}pat${UNDERSCORE}${body('A-Za-z0-9_')}+`,
        String.raw`${START}sk${HYPHEN}ant${HYPHEN}${body('A-Za-z0-9_-')}+`,
        String.raw`${START}sk${HYPHEN}${body('A-Za-z0-9_-')}{16,}`,
        String.raw`${START}xox[bpa]${HYPHEN}${body('A-Za-z0-9-')}+`,
    ].join('|'),
    'g'
)

const BEARER_TOKEN = new RegExp(
    String.raw`${START}[Bb][Ee][Aa][Rr][Ee][Rr](?:\s+|%20|\+)(${body('A-Za-z0-9._~+/=_-', ESCAPE)}+)`,
    'g'
)
// In a query or a fragment, a `+` encodes a space, so it ends the token as a space does.
const BEARER_TOKEN_IN_URL = new RegExp(
    String.raw`${START}[Bb][Ee][Aa][Rr][Ee][Rr](?:\s|%20|\+)+(${body('A-Za-z0-9._~/=_-', ESCAPE)}+)`,
    'g'
)

// A token is judged by its decoded characters, so the digits of `%2F` do not count and `%2E` counts as a dot.
const decodeEscapes = (token: string): string =>
    token.replace(/%([0-9A-Fa-f]{2})/g, (_, hex: string) => String.fromCharCode(parseInt(hex, 16)))
const hasDigit = (token: string): boolean => /[0-9]/.test(decodeEscapes(token))
const looksLikeToken = (token: string): boolean => token.length >= 16 && hasDigit(token)
// Token punctuation, such as the dots of a JWT, marks a credential however short it is.
const looksLikeTokenInUrl = (token: string): boolean =>
    token.length >= 16 || hasDigit(token) || /[._~/=-]/.test(decodeEscapes(token))

const redactSecretShapes = (text: string, bearer: RegExp, isToken: (token: string) => boolean): string =>
    text.replace(bearer, (match, token: string) => (isToken(token) ? REDACTED : match)).replace(SECRET_SHAPES, REDACTED)

const asText = (value: unknown): string => {
    if (value === null || value === undefined) {
        return ''
    }
    try {
        return String(value)
    } catch {
        return ''
    }
}

const authorityStart = (text: string): { start: number; special: boolean } | null => {
    const scheme = SCHEME.exec(text)
    if (scheme && SPECIAL_SCHEMES.has(scheme[1].toLowerCase())) {
        let start = scheme[0].length
        while (text[start] === '/' || text[start] === '\\') {
            start++
        }
        return { start, special: true }
    }
    const prefix = SCHEME_RELATIVE.exec(text)
    return prefix ? { start: prefix[0].length, special: false } : null
}

const delimiterAfter = (text: string, from: number, special: boolean): number => {
    const rest = text.slice(from).search(special ? /[/\\?#]/ : /[/?#]/)
    return rest < 0 ? text.length : from + rest
}

const hasInvalidPort = (authority: string): boolean => {
    const port = authority.startsWith('[')
        ? authority.slice(authority.indexOf(']') + 1).replace(/^:/, '')
        : authority.slice(authority.indexOf(':') + 1)
    const host = authority.startsWith('[') ? authority : authority.slice(0, authority.indexOf(':'))
    return authority.includes(':') && (host === '' || !/^\d*$/.test(port))
}

const nextMatch = (pattern: RegExp, text: string, from: number): number => {
    pattern.lastIndex = from
    return pattern.exec(text)?.index ?? -1
}

const JOINED_URL = /,[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}/g
const QUERY_OR_FRAGMENT = /[?#]/g
const PARAMETER_MARK = /[=&]/g

const stripUserInfo = (text: string): string => {
    const authority = authorityStart(text)
    if (!authority) {
        return text
    }
    const { start, special } = authority
    const end = delimiterAfter(text, start, special)
    let at = text.lastIndexOf('@', end - 1)
    // A password that holds a delimiter ends the authority scan early, which reads the password as an invalid
    // port. The user info then runs to a later `@`, but never into a joined URL, never from a path into its
    // query or fragment, and never across a query parameter, whose value the parameter scan redacts.
    if (at < start && hasInvalidPort(text.slice(start, end))) {
        const next = text.indexOf('@', end)
        const fromPath = text[end] === '/' || text[end] === '\\'
        const query = nextMatch(fromPath ? QUERY_OR_FRAGMENT : PARAMETER_MARK, text, end)
        const joined = nextMatch(JOINED_URL, text, start)
        const beyond = (limit: number): boolean => limit >= 0 && limit < next
        at =
            next < 0 || beyond(query) || beyond(joined)
                ? -1
                : text.lastIndexOf('@', delimiterAfter(text, next, special) - 1)
        if (at >= start && /[&=]/.test(text.slice(at + 1, delimiterAfter(text, at + 1, special)))) {
            at = -1
        }
    }
    return at < start ? text : `${text.slice(0, start)}${text.slice(at + 1)}`
}

const clearParsedUserInfo = (text: string): string => {
    let url: URL
    try {
        url = new URL(text)
    } catch {
        return text
    }
    if (!url.username && !url.password) {
        return text
    }
    url.username = ''
    url.password = ''
    return url.href
}

const paramName = (name: string): string => {
    try {
        return decodeURIComponent(name.replace(/[\t\n\r]/g, '').replace(/\+/g, ' ')).toLowerCase()
    } catch {
        return name.replace(/[\t\n\r]/g, '').toLowerCase()
    }
}

const isCredentialName = (name: string): boolean => {
    const decoded = paramName(name)
    return CREDENTIAL_QUERY_PARAMS.has(decoded) || CREDENTIAL_NAME_SUFFIX.test(decoded)
}

const NAME_END = /[=&?]/g
const SAFE_VALUE_END = /[&?]/g

const CREDENTIAL_VALUE_END = /&/g
// In log text, a comma before another URL also ends a credential value, so a comma-joined second URL is kept.
const CREDENTIAL_VALUE_END_IN_TEXT = /&|,(?=[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})/g

// A `?` in a name or a safe value starts a nested query, such as an unencoded redirect URL, so the scan
// goes on after it. A credential value runs to the next `&`, because a `?` in it is part of the secret.
const redactParams = (params: string, inText: boolean): string => {
    let output = ''
    let start = 0
    while (start < params.length) {
        const nameEnd = nextMatch(NAME_END, params, start)
        if (nameEnd < 0) {
            return output + params.slice(start)
        }
        if (params[nameEnd] === '=' && isCredentialName(params.slice(start, nameEnd))) {
            const valueEnd = nextMatch(
                inText ? CREDENTIAL_VALUE_END_IN_TEXT : CREDENTIAL_VALUE_END,
                params,
                nameEnd + 1
            )
            output += `${params.slice(start, nameEnd)}=${REDACTED}`
            if (valueEnd < 0) {
                return output
            }
            start = params[valueEnd] === '&' ? valueEnd + 1 : valueEnd
            output += params[valueEnd] === '&' ? '&' : ''
            continue
        }
        const end = params[nameEnd] === '=' ? nextMatch(SAFE_VALUE_END, params, nameEnd + 1) : nameEnd
        if (end < 0) {
            return output + params.slice(start)
        }
        output += params.slice(start, end + 1)
        start = end + 1
    }
    return output
}

const NESTED_USER_INFO = /(\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})(?:[^/\\?#&',]|,(?![A-Za-z_][\w.-]*=))*@/g

const scrubUrl = (value: unknown, inText: boolean): string => {
    const outerScrubbed = clearParsedUserInfo(stripUserInfo(asText(value)))
    const withoutUserInfo = inText ? outerScrubbed.replace(NESTED_USER_INFO, '$1') : outerScrubbed
    const hash = withoutUserInfo.indexOf('#')
    const beforeFragment = hash < 0 ? withoutUserInfo : withoutUserInfo.slice(0, hash)
    const fragment = inText && hash >= 0 ? `#${redactParams(withoutUserInfo.slice(hash + 1), true)}` : ''
    const queryStart = beforeFragment.indexOf('?')
    const head = queryStart < 0 ? beforeFragment : beforeFragment.slice(0, queryStart)
    const query = queryStart < 0 ? '' : `?${redactParams(beforeFragment.slice(queryStart + 1), inText)}`
    return (
        redactSecretShapes(head, BEARER_TOKEN, looksLikeTokenInUrl) +
        redactSecretShapes(`${query}${fragment}`, BEARER_TOKEN_IN_URL, looksLikeTokenInUrl)
    )
}

export const scrubUrlForLogs = (value: unknown): string => scrubUrl(value, false)

const URL_SCHEME = String.raw`\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}`
// A host, with optional user info and port, that a comma and a field name follow, as in
// `url=https://a.example.com,owner=x@y`, ends the URL at the comma, so the `@` of a later field is not read
// as the end of user info.
const HOST_BEFORE_FIELD = String.raw`(?:[^\s'"<>\x60/\\?#@,]*@)?(?:\[[0-9A-Fa-f:.]*\]|[^\s'"<>\x60/\\?#@:,]*)(?::[0-9]*)?(?=,[A-Za-z_][\w.-]*=)`
const USER_INFO = String.raw`(?:[^\s'"<>\x60/\\?#@:]*:(?![0-9]*')[^\s"<>\x60/\\?#@]*@)?`
// A URL that a bracket opens before ends at the first closing bracket that a separator or the end of the
// text follows, so `(url#token=x),status=401` keeps its fields. One regex finds both kinds, so the scan never
// goes back over text it read.
const urlUntil = (closer?: string): string => {
    const rest = closer ? `(?:[^\\s'"<>\\x60\\${closer}]|\\${closer}(?![\\s,;]|$))+` : String.raw`[^\s'"<>\x60]+`
    return `${URL_SCHEME}(?:${HOST_BEFORE_FIELD}|${USER_INFO}${rest})`
}
const URL_IN_TEXT = new RegExp(
    [
        ...[
            ['(', ')'],
            ['[', ']'],
            ['{', '}'],
        ].map(([opener, closer]) => `(?<=\\${opener})${urlUntil(closer)}`),
        urlUntil(),
    ].join('|'),
    'g'
)

const AUTHORITY_ENDED = /^[^:]*:[/\\]{2}[^/\\?#]*[/\\?#]/

const QUOTED_URL_END = /[\s"<>`]/
const ENDS_BRACKETED_URL = /^(?:[\s,;]|$)/
const CLOSERS: Record<string, string> = { '(': ')', '[': ']', '{': '}' }
const CLOSES_QUOTE = /[\s"<>`,;:)\]}]/
const SCHEME_AHEAD = /[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}/y

const startsUrl = (text: string, at: number): boolean => {
    SCHEME_AHEAD.lastIndex = at
    return SCHEME_AHEAD.test(text)
}

// Once the authority has ended, a quoted URL runs on to the next whitespace, double quote, angle bracket or
// backtick, because a path can hold a quote. In the query or the fragment, or in a URL that opens after a
// quote, a quote that is followed by a field separator, a closing bracket or the end of the text ends the
// URL instead, so the fields after it are not read as parameters, and a credential value, which has no end
// marker, does not take them.
const endOfQuotedUrl = (text: string, start: number, closer: string | undefined): number => {
    let nameStart = start
    let sawEquals = false
    let inCredential = false
    let inQuery = false
    const quoted = text[start - 1] === "'"
    for (let i = start; i < text.length; i++) {
        const char = text[i]
        if (QUOTED_URL_END.test(char) || (char === closer && ENDS_BRACKETED_URL.test(text.slice(i + 1, i + 2)))) {
            return i
        }
        if (
            char === '&' ||
            char === '#' ||
            (char === '?' && !inCredential) ||
            (char === ',' && inCredential && startsUrl(text, i + 1))
        ) {
            nameStart = i + 1
            sawEquals = false
            inCredential = false
            inQuery ||= char === '?' || char === '#'
        } else if (char === '=' && !sawEquals) {
            sawEquals = true
            inCredential = isCredentialName(text.slice(nameStart, i))
        } else if (
            char === "'" &&
            (inCredential || inQuery || quoted) &&
            (i + 1 === text.length || CLOSES_QUOTE.test(text[i + 1]))
        ) {
            return i
        }
    }
    return text.length
}

// In JSON text, an odd run of backslashes before a double quote escapes it. The last backslash stays
// outside the URL, so redacting a credential value keeps the JSON string valid.
const escapingBackslash = (text: string, start: number, end: number): number => {
    let backslashes = 0
    while (end - backslashes > start && text[end - backslashes - 1] === '\\') {
        backslashes++
    }
    return text[end] === '"' && backslashes % 2 === 1 ? 1 : 0
}

// Text between URLs gets the prose rules only, so a URL keeps the result of the URL rules.
const redactOutsideUrls = (text: string): string => redactSecretShapes(text, BEARER_TOKEN, looksLikeToken)

const scrubUrlsInText = (text: string): string => {
    let output = ''
    let last = 0
    URL_IN_TEXT.lastIndex = 0
    for (let match = URL_IN_TEXT.exec(text); match; match = URL_IN_TEXT.exec(text)) {
        let end = match.index + match[0].length
        // An apostrophe often closes a quoted URL, but a path or a credential value can also hold one.
        if (text[end] === "'" && AUTHORITY_ENDED.test(match[0])) {
            end = endOfQuotedUrl(text, match.index, CLOSERS[text[match.index - 1]])
        }
        end -= escapingBackslash(text, match.index, end)
        output += redactOutsideUrls(text.slice(last, match.index)) + scrubUrl(text.slice(match.index, end), true)
        last = end
        URL_IN_TEXT.lastIndex = end
    }
    return output + redactOutsideUrls(text.slice(last))
}

export const scrubLogText = (text: string): string => (typeof text === 'string' ? scrubUrlsInText(text) : text)
