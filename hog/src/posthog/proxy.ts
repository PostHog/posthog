import type { Env } from '@/core/runtime'

export interface ProxyRoute {
    // The variable that names the proxy, like HTTPS_PROXY, so a hint can say which one to change.
    variable: string
    // The proxy's origin, without a user name or password. Undefined when the value isn't a URL.
    origin: string | undefined
}

function firstSet(env: Env, names: readonly string[]): { name: string; value: string } | undefined {
    for (const name of names) {
        const value = env[name]?.trim()
        if (value) {
            return { name, value }
        }
    }
    return undefined
}

function bypassed(env: Env, hostname: string): boolean {
    const entries = [env.no_proxy, env.NO_PROXY].flatMap((list) => (list ?? '').split(','))
    return entries
        .map((entry) => entry.trim().toLowerCase().replace(/^\./, ''))
        .some((entry) => entry === '*' || (entry !== '' && (hostname === entry || hostname.endsWith(`.${entry}`))))
}

function proxyOrigin(value: string): string | undefined {
    return URL.parse(/^[a-z][a-z0-9+.-]*:\/\//i.test(value) ? value : `http://${value}`)?.origin
}

// The proxy Bun's fetch sends a request to `url` through, read the way Bun reads it: the lowercase
// variable wins, an https URL never falls back to HTTP_PROXY, and NO_PROXY matches a host or its
// subdomains.
export function proxyFor(env: Env, url: URL): ProxyRoute | undefined {
    const names = url.protocol === 'https:' ? ['https_proxy', 'HTTPS_PROXY'] : ['http_proxy', 'HTTP_PROXY']
    const set = firstSet(env, names)
    if (!set || bypassed(env, url.hostname.toLowerCase())) {
        return undefined
    }
    return { variable: set.name, origin: proxyOrigin(set.value) }
}
