const REDACTED = '[REDACTED]'

const CREDENTIAL_PARAMS = new Set([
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
])

const SECRET_SHAPES = [
    /(?<![A-Za-z0-9])ph[sxarhe]_[A-Za-z0-9]+/g,
    /Bearer(?:\s|%20|\+)+[A-Za-z0-9._~+/=-]+/gi,
    /(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]+/g,
    /(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]+/g,
    /(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}/g,
    /(?<![A-Za-z0-9])xox[bpa]-[A-Za-z0-9-]+/g,
]

const AUTHORITY = /^((?:[A-Za-z][A-Za-z0-9+.-]*:)?\/\/)?([^/?#]*)/

const decodedName = (name: string): string => {
    try {
        return decodeURIComponent(name.replace(/\+/g, ' ')).toLowerCase()
    } catch {
        return name.toLowerCase()
    }
}

const redactQuery = (query: string): string =>
    query
        .split('&')
        .map((pair) => {
            const equals = pair.indexOf('=')
            if (equals < 0 || !CREDENTIAL_PARAMS.has(decodedName(pair.slice(0, equals)))) {
                return pair
            }
            return `${pair.slice(0, equals + 1)}${REDACTED}`
        })
        .join('&')

export const scrubUrlForLogs = (url: unknown): string => {
    const text = String(url ?? '')
    const withoutFragment = text.split('#', 1)[0]

    const authority = AUTHORITY.exec(withoutFragment)!
    const prefix = authority[1] ?? ''
    const host = authority[2].slice(authority[2].lastIndexOf('@') + 1)
    const rest = withoutFragment.slice(authority[0].length)

    const queryStart = rest.indexOf('?')
    const path = queryStart < 0 ? rest : rest.slice(0, queryStart)
    const query = queryStart < 0 ? '' : `?${redactQuery(rest.slice(queryStart + 1))}`

    return SECRET_SHAPES.reduce(
        (scrubbed, shape) => scrubbed.replace(shape, REDACTED),
        `${prefix}${host}${path}${query}`
    )
}
