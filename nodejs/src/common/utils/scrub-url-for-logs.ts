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

const AUTHORITY = /^([\x00-\x20]*(?:[A-Za-z][A-Za-z0-9+.-]*:)?\/\/)([^/?#]*)/

const START = String.raw`(?:(?<=%[0-9A-Fa-f]{2})|\b)`
const UNDERSCORE = String.raw`(?:_|%5[Ff])`
const HYPHEN = String.raw`(?:-|%2[Dd])`
const TOKEN_CHAR = String.raw`(?:[A-Za-z0-9._~+=-]|%[0-9A-Fa-f]{2})`

const SECRET_SHAPES = new RegExp(
    [
        String.raw`${START}ph[sxarhe]${UNDERSCORE}[A-Za-z0-9]+`,
        String.raw`${START}[Bb][Ee][Aa][Rr][Ee][Rr](?:\s+|%20|\+)${TOKEN_CHAR}+`,
        String.raw`${START}gh[pousr]${UNDERSCORE}[A-Za-z0-9]+`,
        String.raw`${START}github${UNDERSCORE}pat${UNDERSCORE}[A-Za-z0-9_]+`,
        String.raw`${START}sk${HYPHEN}ant${HYPHEN}[A-Za-z0-9_-]+`,
        String.raw`${START}sk${HYPHEN}[A-Za-z0-9_-]{16,}`,
        String.raw`${START}xox[bpa]${HYPHEN}[A-Za-z0-9-]+`,
    ].join('|'),
    'g'
)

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

const stripUserInfo = (head: string): string => {
    const match = AUTHORITY.exec(head)
    if (!match || !match[2].includes('@')) {
        return head
    }
    const host = match[2].slice(match[2].lastIndexOf('@') + 1)
    return `${match[1]}${host}${head.slice(match[0].length)}`
}

const paramName = (name: string): string => {
    try {
        return decodeURIComponent(name.replace(/\+/g, ' ')).toLowerCase()
    } catch {
        return name.toLowerCase()
    }
}

const redactParam = (param: string): string => {
    const equals = param.indexOf('=')
    if (equals < 0 || !CREDENTIAL_QUERY_PARAMS.has(paramName(param.slice(0, equals)))) {
        return param
    }
    return `${param.slice(0, equals)}=${REDACTED}`
}

export const scrubUrlForLogs = (value: unknown): string => {
    const withoutFragment = asText(value).split('#', 1)[0]
    const queryStart = withoutFragment.indexOf('?')
    const head = queryStart < 0 ? withoutFragment : withoutFragment.slice(0, queryStart)
    const query =
        queryStart < 0
            ? ''
            : `?${withoutFragment
                  .slice(queryStart + 1)
                  .split('&')
                  .map(redactParam)
                  .join('&')}`
    return `${stripUserInfo(head)}${query}`.replace(SECRET_SHAPES, REDACTED)
}
