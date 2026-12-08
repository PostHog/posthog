import { type Region, regionForBaseUrl } from './constants'

// An ID-JAG from the same issuer has another `typ`, so only a Workload Authorization Grant is routed by aud_tenant.
const WORKLOAD_AUTHORIZATION_GRANT_TYPE = 'oauth-wag+jwt'
// A real grant is a few kilobytes. A longer assertion is left for the region to refuse, so the proxy never
// decodes and parses an arbitrarily large payload.
const MAX_ROUTABLE_ASSERTION_LENGTH = 16 * 1024

function decodeSegment(segment: string | undefined): Record<string, unknown> | null {
    if (!segment) {
        return null
    }
    try {
        const base64 = segment.replace(/-/g, '+').replace(/_/g, '/')
        const parsed: unknown = JSON.parse(atob(base64 + '='.repeat((4 - (base64.length % 4)) % 4)))
        return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : null
    } catch {
        return null
    }
}

/**
 * The region a Workload Authorization Grant is for. Its `aud_tenant` claim is the project's URL, like
 * https://eu.posthog.com/project/123, with or without the scheme, so the host names the region. Nothing here is
 * trusted: the regional server verifies the grant and refuses an `aud_tenant` for another region.
 */
export function regionOfWorkloadGrant(assertion: string | null): Region | null {
    if (!assertion || assertion.length > MAX_ROUTABLE_ASSERTION_LENGTH) {
        return null
    }
    const [header, payload] = assertion.split('.', 2)
    if (decodeSegment(header)?.typ !== WORKLOAD_AUTHORIZATION_GRANT_TYPE) {
        return null
    }
    const audTenant = decodeSegment(payload)?.aud_tenant
    if (typeof audTenant !== 'string') {
        return null
    }
    const url = audTenant.includes('://') ? audTenant : `https://${audTenant}`
    return URL.canParse(url) ? regionForBaseUrl(new URL(url).origin) : null
}
