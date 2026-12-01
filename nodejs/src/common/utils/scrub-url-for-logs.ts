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
// An encoded space, tab or line break ends a key or a token, as the raw character would.
const ESCAPE = String.raw`%(?!20|09|0[AaDd])[0-9A-Fa-f]{2}`
const body = (chars: string): string => String.raw`(?:[${chars}]|${ESCAPE})`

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
    String.raw`${START}[Bb][Ee][Aa][Rr][Ee][Rr](?:\s+|%20|\+)(${body('A-Za-z0-9._~+/=_-')}+)`,
    'g'
)

// A token is judged by its decoded characters, so the digits of `%2F` do not count and `%2E` counts as a dot.
const decodeEscapes = (token: string): string =>
    token.replace(/%([0-9A-Fa-f]{2})/g, (_, hex: string) => String.fromCharCode(parseInt(hex, 16)))
const hasDigit = (token: string): boolean => /[0-9]/.test(decodeEscapes(token))
const looksLikeToken = (token: string): boolean => token.length >= 16 && hasDigit(token)
// In a URL, a `+` encodes a space, so a run of short words such as `bond+market+prices` is a search term.
// Token punctuation, such as the dots of a JWT, marks a credential however short it is.
const looksLikeTokenInUrl = (token: string): boolean =>
    hasDigit(token) || /[._~/=-]/.test(decodeEscapes(token)) || token.split('+').some((word) => word.length >= 16)

const redactSecretShapes = (text: string, isToken: (token: string) => boolean): string =>
    text
        .replace(BEARER_TOKEN, (match, token: string) => (isToken(token) ? REDACTED : match))
        .replace(SECRET_SHAPES, REDACTED)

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

const CLOSER: Record<string, string> = { '(': ')', '[': ']', '{': '}' }
const CLOSER_OF = { ')': '(', ']': '[', '}': '{' }
const VALUE_IN_TEXT_STOP = /[&,()[\]{}]/g
const AFTER_CLOSER = /[\s,;]/

// In log text a credential value also ends at a comma before another URL. When a bracket opens right before
// the URL, the matching bracket ends the value too, unless the value opened one itself, so `(url#token=x)`
// keeps its `)` while `password=[REDACTED]` stays whole on a second pass.
const credentialValueEnd = (params: string, from: number, inText: boolean, closer?: string): number => {
    if (!inText) {
        return params.indexOf('&', from)
    }
    let depth = 0
    for (
        let at = nextMatch(VALUE_IN_TEXT_STOP, params, from);
        at >= 0;
        at = nextMatch(VALUE_IN_TEXT_STOP, params, at + 1)
    ) {
        const char = params[at]
        if (char === '&' || (char === ',' && startsUrl(params, at + 1))) {
            return at
        }
        if (closer === undefined) {
            continue
        }
        if (CLOSER[char] === closer) {
            depth++
        } else if (char === closer) {
            const next = params[at + 1]
            if (depth === 0 && (next === undefined || AFTER_CLOSER.test(next))) {
                return at
            }
            depth = Math.max(0, depth - 1)
        }
    }
    return -1
}

// A `?` in a name or a safe value starts a nested query, such as an unencoded redirect URL, so the scan
// goes on after it. A credential value runs to the next `&`, because a `?` in it is part of the secret.
const redactParams = (params: string, inText: boolean, closer?: string): string => {
    let output = ''
    let start = 0
    while (start < params.length) {
        const nameEnd = nextMatch(NAME_END, params, start)
        if (nameEnd < 0) {
            return output + params.slice(start)
        }
        if (params[nameEnd] === '=' && isCredentialName(params.slice(start, nameEnd))) {
            const valueEnd = credentialValueEnd(params, nameEnd + 1, inText, closer)
            output += `${params.slice(start, nameEnd)}=${REDACTED}`
            if (valueEnd < 0) {
                return output
            }
            if (params[valueEnd] in CLOSER_OF) {
                return output + params.slice(valueEnd)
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

const scrubUrl = (value: unknown, inText: boolean, closer?: string): string => {
    const outerScrubbed = clearParsedUserInfo(stripUserInfo(asText(value)))
    const withoutUserInfo = inText ? outerScrubbed.replace(NESTED_USER_INFO, '$1') : outerScrubbed
    const hash = withoutUserInfo.indexOf('#')
    const beforeFragment = hash < 0 ? withoutUserInfo : withoutUserInfo.slice(0, hash)
    const fragment = inText && hash >= 0 ? `#${redactParams(withoutUserInfo.slice(hash + 1), true, closer)}` : ''
    const queryStart = beforeFragment.indexOf('?')
    const head = queryStart < 0 ? beforeFragment : beforeFragment.slice(0, queryStart)
    const query = queryStart < 0 ? '' : `?${redactParams(beforeFragment.slice(queryStart + 1), inText, closer)}`
    return redactSecretShapes(`${head}${query}${fragment}`, looksLikeTokenInUrl)
}

export const scrubUrlForLogs = (value: unknown): string => scrubUrl(value, false)

// A host, with an optional port, that a comma and a field name follow, as in
// `url=https://a.example.com,owner=x@y`, ends the URL at the comma, so the `@` of a later field is not read
// as the end of user info.
const URL_IN_TEXT =
    /\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}(?:(?:\[[0-9A-Fa-f:.]*\]|[^\s'"<>`/\\?#@:,]*)(?::[0-9]*)?(?=,[A-Za-z_][\w.-]*=)|(?:[^\s'"<>`/\\?#@:]*:(?![0-9]*')[^\s"<>`/\\?#@]*@)?[^\s'"<>`]+)/g

const AUTHORITY_ENDED = /^[^:]*:[/\\]{2}[^/\\?#]*[/\\?#]/

const QUOTED_URL_END = /[\s"<>`]/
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
const endOfQuotedUrl = (text: string, start: number): number => {
    let nameStart = start
    let sawEquals = false
    let inCredential = false
    let inQuery = false
    const quoted = text[start - 1] === "'"
    for (let i = start; i < text.length; i++) {
        const char = text[i]
        if (QUOTED_URL_END.test(char)) {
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

const scrubUrlsInText = (text: string): string => {
    let output = ''
    let last = 0
    URL_IN_TEXT.lastIndex = 0
    for (let match = URL_IN_TEXT.exec(text); match; match = URL_IN_TEXT.exec(text)) {
        let end = match.index + match[0].length
        // An apostrophe often closes a quoted URL, but a path or a credential value can also hold one.
        if (text[end] === "'" && AUTHORITY_ENDED.test(match[0])) {
            end = endOfQuotedUrl(text, match.index)
        }
        end -= escapingBackslash(text, match.index, end)
        const closer = match.index > 0 ? CLOSER[text[match.index - 1]] : undefined
        output += text.slice(last, match.index) + scrubUrl(text.slice(match.index, end), true, closer)
        last = end
        URL_IN_TEXT.lastIndex = end
    }
    return output + text.slice(last)
}

export const scrubLogText = (text: string): string =>
    typeof text === 'string' ? redactSecretShapes(scrubUrlsInText(text), looksLikeToken) : text
