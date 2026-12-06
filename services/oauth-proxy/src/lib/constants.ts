export type Region = 'us' | 'eu'

export const POSTHOG_US_BASE_URL = 'https://us.posthog.com'
export const POSTHOG_EU_BASE_URL = 'https://eu.posthog.com'

// Matches AGENT_AUTH_SKILL_URL in posthog/api/oauth/metadata.py.
export const AGENT_MANIFEST_URL = 'https://posthog.com/auth.md'

export const REGION_BASE_URLS: Record<Region, string> = {
    us: POSTHOG_US_BASE_URL,
    eu: POSTHOG_EU_BASE_URL,
}

export function toRegion(value: string | undefined | null): Region {
    return value?.toLowerCase() === 'eu' ? 'eu' : 'us'
}

export function isRegion(value: unknown): value is Region {
    return value === 'us' || value === 'eu'
}

// Matches OAUTH_ACCESS_TOKEN_PREFIX and OAUTH_REFRESH_TOKEN_PREFIX in posthog/models/utils.py.
export const OAUTH_ACCESS_TOKEN_PREFIX = 'pha_'
export const OAUTH_REFRESH_TOKEN_PREFIX = 'phr_'

// A regional server starts each code and refresh token it issues with its region, then the 44 base57
// characters of generate_random_token() (posthog/models/utils.py). An untagged code or refresh token
// never has that length, so it never reads as tagged.
const REGION_TAGGED_BODY = /^(us|eu)[2-9a-km-zA-HJ-NP-Z]{44}$/

export function regionTag(credential: string | null, prefix: string = ''): Region | null {
    if (!credential?.startsWith(prefix)) {
        return null
    }
    const tag = REGION_TAGGED_BODY.exec(credential.slice(prefix.length))?.[1]
    return isRegion(tag) ? tag : null
}

export function baseUrlForRegion(region: Region): string {
    return REGION_BASE_URLS[region]
}

export function regionForBaseUrl(baseUrl: string): Region | null {
    const match = Object.entries(REGION_BASE_URLS).find(([, url]) => url === baseUrl)
    return match ? (match[0] as Region) : null
}

export function proxyOrigin(request: Request): string {
    return new URL(request.url).origin
}

export const CALLBACK_PATH = '/oauth/callback/'

/** Registered at DCR. A region accepts each client's own path under it, see OAuthApplication.redirect_uri_allowed. */
export function sharedCallbackUrl(origin: string): string {
    return `${origin}${CALLBACK_PATH}`
}

export function clientCallbackUrl(origin: string, regionalClientId: string): string {
    return `${sharedCallbackUrl(origin)}${encodeURIComponent(regionalClientId)}/`
}

/** Whether a path has the shape `clientCallbackUrl` builds: one segment under the shared callback. */
export function isClientCallbackPath(pathname: string): boolean {
    return pathname.startsWith(CALLBACK_PATH) && /^[^/]+\/$/.test(pathname.slice(CALLBACK_PATH.length))
}
