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
    'authorization',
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

const START = String.raw`(?:(?<=%[0-9A-Fa-f]{2})|(?<![A-Za-z0-9_]))`
const UNDERSCORE = String.raw`(?:_|%5[Ff])`
const HYPHEN = String.raw`(?:-|%2[Dd])`
const ESCAPE = String.raw`%(?!20|09|0[AaDd])[0-9A-Fa-f]{2}`
const KEY_ESCAPE = String.raw`%(?:3[0-9]|[46][1-9A-Fa-f]|[57][0-9Aa]|5[Ff]|2[Dd])`
const body = (chars: string, escape = KEY_ESCAPE): string => String.raw`(?:[${chars}]|${escape})`
const escapeOf = (char: string): string =>
    `%${char
        .charCodeAt(0)
        .toString(16)
        .toUpperCase()
        .replace(/[A-F]/g, (digit) => `[${digit}${digit.toLowerCase()}]`)}`
const literal = (chars: string): string => [...chars].map((char) => `(?:${char}|${escapeOf(char)})`).join('')
const oneOf = (chars: string): string => `(?:[${chars}]|${[...chars].map(escapeOf).join('|')})`

const SECRET_SHAPES = new RegExp(
    [
        String.raw`${START}${literal('ph')}${oneOf('sxarhe')}${UNDERSCORE}${body('A-Za-z0-9')}+`,
        String.raw`${START}${literal('gh')}${oneOf('pousr')}${UNDERSCORE}${body('A-Za-z0-9')}+`,
        String.raw`${START}${literal('github')}${UNDERSCORE}${literal('pat')}${UNDERSCORE}${body('A-Za-z0-9_')}+`,
        String.raw`${START}${literal('sk')}${HYPHEN}${literal('ant')}${HYPHEN}${body('A-Za-z0-9_-')}+`,
        String.raw`${START}${literal('sk')}${HYPHEN}${body('A-Za-z0-9_-')}{16,}`,
        String.raw`${START}${literal('xox')}${oneOf('bpa')}${HYPHEN}${body('A-Za-z0-9-')}+`,
    ].join('|'),
    'g'
)

const BEARER_TOKEN = new RegExp(
    String.raw`${START}[Bb][Ee][Aa][Rr][Ee][Rr](?:\s+|%20|\+)(${body('A-Za-z0-9._~+/=_-', ESCAPE)}+)`,
    'g'
)
const AUTHORIZATION_BEARER = new RegExp(
    String.raw`(${START}[Aa][Uu][Tt][Hh][Oo][Rr][Ii][Zz][Aa][Tt][Ii][Oo][Nn]["']?\s*[:=]\s*(?:["']\s*)?)[Bb][Ee][Aa][Rr][Ee][Rr](?:\s+|%20|\+)${body('A-Za-z0-9._~+/=_-', ESCAPE)}+`,
    'g'
)
const BEARER_TOKEN_IN_URL = new RegExp(
    String.raw`${START}[Bb][Ee][Aa][Rr][Ee][Rr](?:\s|%20|\+)+(${body('A-Za-z0-9._~+/=_-', ESCAPE)}+)`,
    'g'
)

const decodeEscapes = (token: string): string =>
    token.replace(/%([0-9A-Fa-f]{2})/g, (_, hex: string) => String.fromCharCode(parseInt(hex, 16)))
const hasDigit = (token: string): boolean => /[0-9]/.test(decodeEscapes(token))
const hasMixedCase = (token: string): boolean => {
    const decoded = decodeEscapes(token)
    return /[a-z]/.test(decoded) && /[A-Z]/.test(decoded.slice(1))
}
const looksLikeToken = (token: string): boolean => token.length >= 16 && (hasDigit(token) || hasMixedCase(token))
const looksLikeTokenPart = (part: string): boolean => {
    const decoded = decodeEscapes(part)
    return part.length >= 16 || /[._~+/=-]/.test(decoded) || (/[0-9]/.test(decoded) && /[A-Za-z]/.test(decoded))
}
const looksLikeTokenInUrl = (token: string): boolean => token.split('+').some(looksLikeTokenPart)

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

const quotedUserWithoutPassword = (userInfo: string): boolean => userInfo.includes("'") && !userInfo.includes(':')
const looksLikeHost = (text: string): boolean =>
    !/[/\\?#&=]/.test(text) && (/[.:[]/.test(text) || text.toLowerCase() === 'localhost')

const stripUserInfo = (text: string, inText: boolean): string => {
    const authority = authorityStart(text)
    if (!authority) {
        return text
    }
    const { start, special } = authority
    const end = delimiterAfter(text, start, special)
    let at = text.lastIndexOf('@', end - 1)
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
        if (at >= start && !looksLikeHost(text.slice(at + 1, delimiterAfter(text, at + 1, special)))) {
            at = -1
        }
    }
    if (inText && at >= start && quotedUserWithoutPassword(text.slice(start, at))) {
        return text
    }
    return at < start ? text : `${text.slice(0, start)}${text.slice(at + 1)}`
}

const clearParsedUserInfo = (text: string, inText: boolean): string => {
    let url: URL
    try {
        url = new URL(text)
    } catch {
        return text
    }
    if ((!url.username && !url.password) || (inText && !url.password && /'|%27/.test(url.username))) {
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
const PLAIN_VALUE_END = /&/g
const CREDENTIAL_VALUE_END = /&/g
const REDIRECT_VALUE = /[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}|[/\\]/y
const TOKEN_VALUE = /[A-Za-z0-9._~+/=:@*$?!-]*(?:%[0-9A-Fa-f]{2}[A-Za-z0-9._~+/=:@*$?!-]*)*/y
const NAME_BREAK = /[^\S\t\n\r]|[()'"`,;[\]{}<>|\\]/

const safeValueEnd = (params: string, valueStart: number): number => {
    REDIRECT_VALUE.lastIndex = valueStart
    return nextMatch(REDIRECT_VALUE.test(params) ? SAFE_VALUE_END : PLAIN_VALUE_END, params, valueStart)
}

const tokenValueEnd = (params: string, valueStart: number): number => {
    TOKEN_VALUE.lastIndex = valueStart
    TOKEN_VALUE.test(params)
    return TOKEN_VALUE.lastIndex
}

const nameInText = (name: string): string => {
    let start = name.length
    while (start > 0 && !NAME_BREAK.test(name[start - 1])) {
        start--
    }
    return name.slice(start)
}

const redactParams = (params: string, inText: boolean): string => {
    let output = ''
    let start = 0
    while (start < params.length) {
        const nameEnd = nextMatch(NAME_END, params, start)
        if (nameEnd < 0) {
            return output + params.slice(start)
        }
        const name = params.slice(start, nameEnd)
        if (params[nameEnd] === '=' && isCredentialName(inText ? nameInText(name) : name)) {
            if (inText) {
                const valueEnd = tokenValueEnd(params, nameEnd + 1)
                output += `${name}=${valueEnd > nameEnd + 1 ? REDACTED : ''}`
                start = valueEnd
                continue
            }
            const valueEnd = nextMatch(CREDENTIAL_VALUE_END, params, nameEnd + 1)
            output += `${name}=${REDACTED}`
            if (valueEnd < 0) {
                return output
            }
            output += '&'
            start = valueEnd + 1
            continue
        }
        const end = params[nameEnd] === '=' ? safeValueEnd(params, nameEnd + 1) : nameEnd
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
    const outerScrubbed = clearParsedUserInfo(stripUserInfo(asText(value), inText), inText)
    const withoutUserInfo = outerScrubbed.replace(NESTED_USER_INFO, '$1')
    const hash = withoutUserInfo.indexOf('#')
    const beforeFragment = hash < 0 ? withoutUserInfo : withoutUserInfo.slice(0, hash)
    const fragment = inText && hash >= 0 ? `#${redactParams(withoutUserInfo.slice(hash + 1), true)}` : ''
    const queryStart = beforeFragment.indexOf('?')
    const head = queryStart < 0 ? beforeFragment : beforeFragment.slice(0, queryStart)
    const query = queryStart < 0 ? '' : `?${redactParams(beforeFragment.slice(queryStart + 1), inText)}`
    const isToken = inText ? looksLikeTokenInUrl : (): boolean => true
    return (
        redactSecretShapes(head, BEARER_TOKEN, isToken) +
        redactSecretShapes(`${query}${fragment}`, BEARER_TOKEN_IN_URL, isToken)
    )
}

export const scrubUrlForLogs = (value: unknown): string => scrubUrl(value, false)

const URL_REST = String.raw`[^\s"<>${'`'},]*(?:,(?![A-Za-z_][\w.-]*=|[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})[^\s"<>${'`'},]*)*`
const URL_IN_TEXT = new RegExp(String.raw`\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}${URL_REST}`, 'g')
const CREDENTIAL_FIELD_AHEAD = /,([A-Za-z_][\w.-]*)=/y
const URL_CONTINUES = new RegExp(URL_REST, 'y')

const URL_IGNORED = /[\t\n\r]/
const NAME_STOP = /[\s"<>`,=&?#]/
const AUTHORITY_END = /[/\\?#@]/
const SCHEME_AND_SLASHES = /[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}/y

const credentialNameAcrossBreak = (text: string, start: number, end: number): number => {
    if (!URL_IGNORED.test(text[end] ?? '')) {
        return -1
    }
    let mark = end - 1
    while (mark >= start && text[mark] !== '?' && text[mark] !== '&' && text[mark] !== '=') {
        mark--
    }
    if (mark < start || text[mark] === '=') {
        return -1
    }
    let equals = end
    while (equals < text.length && (URL_IGNORED.test(text[equals]) || !NAME_STOP.test(text[equals]))) {
        equals++
    }
    return text[equals] === '=' && isCredentialName(nameInText(text.slice(mark + 1, equals))) ? equals : -1
}

const userInfoAcrossQuote = (text: string, start: number, end: number): number => {
    if (text[end] !== '"') {
        return -1
    }
    SCHEME_AND_SLASHES.lastIndex = start
    if (!SCHEME_AND_SLASHES.test(text)) {
        return -1
    }
    for (let index = SCHEME_AND_SLASHES.lastIndex; index < end; index++) {
        if (AUTHORITY_END.test(text[index])) {
            return -1
        }
    }
    let at = end + 1
    while (at < text.length && !/[\s",]/.test(text[at]) && !AUTHORITY_END.test(text[at])) {
        at++
    }
    return text[at] === '@' ? at : -1
}

const continueUrl = (text: string, from: number): number => {
    URL_CONTINUES.lastIndex = from
    URL_CONTINUES.exec(text)
    return URL_CONTINUES.lastIndex
}

const endOfUrl = (text: string, start: number, end: number): number => {
    for (;;) {
        CREDENTIAL_FIELD_AHEAD.lastIndex = end
        const field = CREDENTIAL_FIELD_AHEAD.exec(text)
        if (field && isCredentialName(field[1])) {
            end = continueUrl(text, CREDENTIAL_FIELD_AHEAD.lastIndex)
            continue
        }
        const resume = Math.max(credentialNameAcrossBreak(text, start, end), userInfoAcrossQuote(text, start, end))
        if (resume < 0) {
            return end
        }
        end = continueUrl(text, resume)
    }
}

const redactOutsideUrls = (text: string): string =>
    redactSecretShapes(text.replace(AUTHORIZATION_BEARER, `$1${REDACTED}`), BEARER_TOKEN, looksLikeToken)

const scrubUrlsInText = (text: string): string => {
    let output = ''
    let last = 0
    URL_IN_TEXT.lastIndex = 0
    for (let match = URL_IN_TEXT.exec(text); match; match = URL_IN_TEXT.exec(text)) {
        const end = endOfUrl(text, match.index, match.index + match[0].length)
        output += redactOutsideUrls(text.slice(last, match.index)) + scrubUrl(text.slice(match.index, end), true)
        last = end
        URL_IN_TEXT.lastIndex = end
    }
    return output + redactOutsideUrls(text.slice(last))
}

export const scrubLogText = (text: string): string => {
    if (typeof text !== 'string') {
        return text
    }
    try {
        return scrubUrlsInText(text)
    } catch {
        return REDACTED
    }
}
