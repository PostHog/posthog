import { redirectToRegionalAuthorize } from '@/handlers/authorize'
import { HTML_PAGE_HEADERS, isClientCallbackPath } from '@/lib/constants'
import { getPendingCallback } from '@/lib/kv'
import { errorResponse } from '@/lib/validation'

import CONNECTION_EXPIRED_HTML from '../static/connection-expired.html'

export const SWITCH_REGION_PATH = '/oauth/switch-region/'

// The answer depends on KV, so a cached copy could outlive a record that arrives late.
const CONNECTION_EXPIRED_HEADERS: Record<string, string> = { ...HTML_PAGE_HEADERS, 'Cache-Control': 'no-store' }

const NOT_FORWARDED_PARAMS = new Set(['client_id', 'redirect_uri', 'state', '_region'])

export async function handleSwitchRegion(request: Request, kv: KVNamespace): Promise<Response> {
    const url = new URL(request.url)
    const targetRegion = url.searchParams.get('_region')
    if (targetRegion !== 'us' && targetRegion !== 'eu') {
        return errorResponse({ error: 'invalid_request', error_description: '_region must be us or eu' })
    }

    const callbackPath = ownCallbackPath(url.searchParams.get('redirect_uri'), url.origin)
    if (!callbackPath) {
        return errorResponse({
            error: 'invalid_request',
            error_description: 'redirect_uri is not a client callback of this proxy',
        })
    }

    const nonce = url.searchParams.get('state')
    const record = nonce ? await getPendingCallback(kv, callbackPath, nonce) : null
    if (!record?.client_id) {
        return new Response(CONNECTION_EXPIRED_HTML, { status: 400, headers: CONNECTION_EXPIRED_HEADERS })
    }
    if (record.region === targetRegion) {
        return errorResponse({ error: 'invalid_request', error_description: 'The flow already uses this region' })
    }

    const authorizeUrl = new URL('/oauth/authorize/', url.origin)
    authorizeUrl.searchParams.set('client_id', record.client_id)
    authorizeUrl.searchParams.set('redirect_uri', record.redirect_uri)
    if (record.state !== null) {
        authorizeUrl.searchParams.set('state', record.state)
    }
    for (const [key, value] of url.searchParams) {
        if (!NOT_FORWARDED_PARAMS.has(key)) {
            authorizeUrl.searchParams.append(key, value)
        }
    }
    return redirectToRegionalAuthorize(authorizeUrl, targetRegion, kv)
}

function ownCallbackPath(redirectUri: string | null, origin: string): string | null {
    if (!redirectUri) {
        return null
    }
    let parsed: URL
    try {
        parsed = new URL(redirectUri)
    } catch {
        return null
    }
    // An exact match also refuses credentials, a query or a fragment, which `clientCallbackUrl` never adds.
    if (parsed.href !== `${origin}${parsed.pathname}` || !isClientCallbackPath(parsed.pathname)) {
        return null
    }
    return parsed.pathname
}
