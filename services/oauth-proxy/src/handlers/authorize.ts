import { type Region, baseUrlForRegion, clientCallbackUrl } from '@/lib/constants'
import {
    type ClientMapping,
    PKCE_ROUTE_TTL,
    getClientMapping,
    putCallbackRedirectUri,
    putPendingCallback,
    putPkceRoute,
    putRegionSelection,
    regionalClientIdFor,
} from '@/lib/kv'
import { type ValidationError, errorResponse } from '@/lib/validation'

import REGION_PICKER_HTML from '../static/region-picker.html'

const REGION_PICKER_HEADERS: Record<string, string> = {
    'Content-Type': 'text/html; charset=utf-8',
    // Bundled at deploy time; identical for all OAuth flows until the next deploy.
    'Cache-Control': 'public, max-age=3600, s-maxage=86400, stale-while-revalidate=604800',
    'X-Frame-Options': 'DENY',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
}

const FLOW_OWNER_COOKIE = '__Host-ph_oauth_flow'

// Prevent open redirects: for clients registered through the proxy (which have
// stored redirect_uris), the requested redirect_uri must be one of them. Legacy
// clients without stored redirect_uris fall through to regional server validation.
function validateRegisteredRedirectUri(
    redirectUri: string | null,
    mapping: ClientMapping | null
): ValidationError | null {
    if (mapping?.redirect_uris && redirectUri && !mapping.redirect_uris.includes(redirectUri)) {
        return {
            error: 'invalid_request',
            error_description: 'redirect_uri is not registered for this client',
        }
    }
    return null
}

/**
 * OAuth Authorization — region picker + redirect.
 *
 * When the MCP client (or any OAuth client) sends the user to /oauth/authorize/,
 * we show a region picker page. After the user selects their region, we:
 * 1. Store the region selection in KV (for the token exchange step)
 * 2. Translate the proxy client_id to the regional client_id
 * 3. Redirect the user to the correct regional /oauth/authorize/ with all params
 */
export async function handleAuthorize(request: Request, kv: KVNamespace): Promise<Response> {
    const url = new URL(request.url)
    const cookieHeader = request.headers.get('Cookie')

    // If region is already selected (via query param from the picker page),
    // redirect to the regional authorize endpoint
    const selectedRegion = url.searchParams.get('_region') as Region | null
    if (selectedRegion === 'us' || selectedRegion === 'eu') {
        return redirectToRegionalAuthorize(url, selectedRegion, kv, cookieHeader)
    }

    const liveRegion = soleLiveRegion(cookieHeader)
    if (liveRegion) {
        return redirectToRegionalAuthorize(url, liveRegion, kv, cookieHeader)
    }

    // Show the region picker page (JS reads query params from window.location.search)
    return new Response(REGION_PICKER_HTML, { headers: REGION_PICKER_HEADERS })
}

/**
 * Reads `SameSite=Lax` cookies, which is the only kind that survives the cross-site top-level
 * navigation an OAuth client sends the visitor here with. `ph_current_instance` and the other
 * `Strict` cookies are withheld on that hop and never reach this code.
 */
function soleLiveRegion(cookieHeader: string | null): Region | null {
    if (!cookieHeader) {
        return null
    }
    const names = new Set(cookieHeader.split(';').map((c) => c.trim().split('=')[0]))
    const [sole, second] = (['us', 'eu'] as const).filter((region) => names.has(`ph_authenticated_${region}`))
    return sole && !second ? sole : null
}

function cookieValue(cookieHeader: string | null, name: string): string | null {
    for (const cookie of cookieHeader?.split(';') ?? []) {
        const [key, ...value] = cookie.trim().split('=')
        if (key === name) {
            return value.join('=')
        }
    }
    return null
}

async function redirectToRegionalAuthorize(
    url: URL,
    region: Region,
    kv: KVNamespace,
    cookieHeader: string | null
): Promise<Response> {
    const clientId = url.searchParams.get('client_id')
    const state = url.searchParams.get('state')
    const originalRedirectUri = url.searchParams.get('redirect_uri')
    const mapping = clientId ? await getClientMapping(kv, clientId) : null
    const regionalClientId = mapping ? regionalClientIdFor(mapping, region) : clientId

    const redirectUriError = validateRegisteredRedirectUri(originalRedirectUri, mapping)
    if (redirectUriError) {
        return errorResponse(redirectUriError)
    }

    const kvWrites: Promise<void>[] = []
    if (clientId) {
        kvWrites.push(putRegionSelection(kv, clientId, region))
    }

    const codeChallenge = url.searchParams.get('code_challenge')
    const flowOwner =
        clientId && codeChallenge && !mapping
            ? (cookieValue(cookieHeader, FLOW_OWNER_COOKIE) ?? crypto.randomUUID())
            : null
    if (clientId && codeChallenge && flowOwner) {
        kvWrites.push(
            putPkceRoute(kv, clientId, codeChallenge, region, flowOwner).then((moved) => {
                if (!moved) {
                    console.warn(JSON.stringify({ handler: 'authorize', error: 'pkce_route_owned_by_another_browser' }))
                }
            })
        )
    }

    // Only proxy-registered clients have the proxy callback in their registered redirect_uris.
    const callbackUrl = mapping?.redirect_uris
        ? clientCallbackUrl(url.origin, regionalClientIdFor(mapping, region))
        : null
    let nonce: string | null = null
    if (callbackUrl && originalRedirectUri) {
        // A proxy nonce keys the record so knowing the client's state cannot overwrite it.
        nonce = crypto.randomUUID()
        kvWrites.push(
            putPendingCallback(kv, new URL(callbackUrl).pathname, nonce, {
                redirect_uri: originalRedirectUri,
                state: state ?? null,
                region,
                client_id: clientId ?? undefined,
            })
        )
        if (clientId) {
            kvWrites.push(putCallbackRedirectUri(kv, clientId, originalRedirectUri))
        }
    }

    await Promise.all(kvWrites)

    // Build the regional authorize URL with all original params
    const regionalBase = baseUrlForRegion(region)
    const regionalUrl = new URL('/oauth/authorize/', regionalBase)

    // Copy all params except our internal _region param
    for (const [key, value] of url.searchParams.entries()) {
        if (key === '_region') {
            continue
        }
        if (key === 'state' && nonce) {
            continue
        }
        if (key === 'client_id' && regionalClientId) {
            regionalUrl.searchParams.set(key, regionalClientId)
        } else if (key === 'redirect_uri' && callbackUrl) {
            // The client always talks back to the proxy, never directly to the regional server.
            regionalUrl.searchParams.set(key, callbackUrl)
        } else {
            regionalUrl.searchParams.set(key, value)
        }
    }
    if (nonce) {
        regionalUrl.searchParams.set('state', nonce)
    }

    const headers = new Headers({ Location: regionalUrl.toString() })
    if (flowOwner) {
        headers.set(
            'Set-Cookie',
            `${FLOW_OWNER_COOKIE}=${flowOwner}; Max-Age=${PKCE_ROUTE_TTL}; Path=/; Secure; HttpOnly; SameSite=Lax`
        )
    }
    return new Response(null, { status: 302, headers })
}
