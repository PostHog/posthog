import { envValue } from './globals'
import type { Env } from './runtime'

export interface ProxyRoute {
    variable: string
    // Without the user name and password, so it can go into output.
    origin: string | undefined
    noProxyVariable: string
}

function setValue(env: Env, names: readonly string[]): { name: string; value: string } | undefined {
    const set = envValue(env, names)
    return set && set.value !== '""' && set.value !== "''" ? set : undefined
}

function bypassed(list: string, url: URL): boolean {
    const entries = list.split(',')
    const hosts = [url.hostname.toLowerCase(), url.host.toLowerCase()]
    return entries
        .map((entry) => entry.trim().toLowerCase().replace(/^\./, ''))
        .some(
            (entry) =>
                entry === '*' || (entry !== '' && hosts.some((host) => host === entry || host.endsWith(`.${entry}`)))
        )
}

function proxyOrigin(value: string): string | undefined {
    const url = /^[a-z][a-z0-9+.-]*:\/\//i.test(value) ? value : `http://${value}`
    const origin = URL.parse(url)?.origin
    // A / ? # or \ that isn't percent-encoded in the user info ends the host early, so the origin would
    // be made of the user name or password. The proxy host always follows the last @.
    const at = url.lastIndexOf('@')
    const afterUserInfo =
        at === -1 ? origin : URL.parse(url.slice(0, url.indexOf('//') + 2) + url.slice(at + 1))?.origin
    return origin && origin !== 'null' && origin === afterUserInfo ? origin : undefined
}

// Bun's fetch picks the proxy, so this follows Bun's rules: the lowercase variable wins, an https URL
// never falls back to HTTP_PROXY, and only the first NO_PROXY list that is set counts.
export function proxyFor(env: Env, url: URL): ProxyRoute | undefined {
    const set = setValue(env, url.protocol === 'https:' ? ['https_proxy', 'HTTPS_PROXY'] : ['http_proxy', 'HTTP_PROXY'])
    const noProxy = setValue(env, ['no_proxy', 'NO_PROXY'])
    if (!set || bypassed(noProxy?.value ?? '', url)) {
        return undefined
    }
    return { variable: set.name, origin: proxyOrigin(set.value), noProxyVariable: noProxy?.name ?? 'NO_PROXY' }
}
