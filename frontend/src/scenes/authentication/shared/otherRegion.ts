import { CLOUD_HOSTNAMES } from 'lib/constants'
import { getRelativeNextPath } from 'lib/utils/url'

import { type PreflightStatus, Region } from '~/types'

export type CloudRegion = Region.US | Region.EU

// pinned: the origin services/oauth-proxy serves from. The backend names its callback in OAUTH_PROXY_CALLBACK_URLS.
const OAUTH_PROXY_ORIGINS: readonly string[] = ['https://oauth.posthog.com']

export function otherRegionOf(region: Region): Region {
    return region === Region.US ? Region.EU : Region.US
}

// Preserve the query string (e.g. `next`) but always land on the login page of the other region.
export function otherRegionLoginUrl(region: Region, search: string): string {
    return `https://${CLOUD_HOSTNAMES[otherRegionOf(region)]}/login${search}`
}

export function otherCloudRegion(preflight: PreflightStatus | null): CloudRegion | null {
    if (!preflight?.cloud) {
        return null
    }
    if (preflight.region === Region.US) {
        return Region.EU
    }
    if (preflight.region === Region.EU) {
        return Region.US
    }
    return null
}

function originOf(url: string | null): string | null {
    if (!url) {
        return null
    }
    try {
        return new URL(url).origin
    } catch {
        return null
    }
}

function authorizeRequestIn(next: unknown): URL | null {
    const nextPath = typeof next === 'string' ? getRelativeNextPath(next, location) : null
    if (!nextPath) {
        return null
    }
    const authorize = new URL(nextPath, location.origin)
    return ['/oauth/authorize', '/oauth/authorize/'].includes(authorize.pathname) ? authorize : null
}

export function isAuthorizeRequest(next: unknown): boolean {
    return authorizeRequestIn(next) !== null
}

export function oauthProxySwitchRegionUrl(next: unknown, region: CloudRegion): string | null {
    const authorize = authorizeRequestIn(next)
    if (!authorize) {
        return null
    }
    const proxyOrigin = originOf(authorize.searchParams.get('redirect_uri'))
    if (!proxyOrigin || !OAUTH_PROXY_ORIGINS.includes(proxyOrigin)) {
        return null
    }
    const switchUrl = new URL('/oauth/switch-region/', proxyOrigin)
    authorize.searchParams.forEach((value, key) => switchUrl.searchParams.append(key, value))
    switchUrl.searchParams.set('_region', region.toLowerCase())
    return switchUrl.toString()
}

export async function hasAccountInRegion(region: CloudRegion, email: string): Promise<boolean> {
    try {
        // nosemgrep: no-raw-fetch-to-api-outside-api-layer -- the app's API client would send this region's credentials and CSRF token to the other region
        const response = await fetch(`https://${CLOUD_HOSTNAMES[region]}/api/login/precheck/`, {
            method: 'POST',
            credentials: 'omit',
            // The page URL carries the OAuth flow's state, which the other region has no use for
            referrerPolicy: 'no-referrer',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email }),
        })
        if (!response.ok) {
            return false
        }
        const precheck = (await response.json()) as { account_exists?: unknown } | null
        return precheck?.account_exists === true
    } catch {
        return false
    }
}
