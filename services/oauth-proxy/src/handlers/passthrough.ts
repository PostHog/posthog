import { POSTHOG_EU_BASE_URL, POSTHOG_US_BASE_URL, type Region } from '@/lib/constants'
import { type SigningKeyEnv, proxyJwks } from '@/lib/idtoken'
import { getClientMapping, getRefreshRoute, resolveMappingRewrite } from '@/lib/kv'
import { preferClientError, proxyPostWithClientId, proxyToRegion, tryBothRegions } from '@/lib/proxy'
import { errorResponse } from '@/lib/validation'

/**
 * Passthrough handlers for OAuth endpoints that simply need to reach the correct region.
 */

// Every relying party fetches this on its first ID token verification. Signing keys rotate in months.
const JWKS_CACHE_TTL_MS = 600 * 1000

let cachedJwks: { body: string; cachedUntil: number } | null = null

/**
 * Revoke token in both regions, each with its own client_id for a client registered through the proxy.
 */
export async function handleRevoke(request: Request, kv: KVNamespace): Promise<Response> {
    return revokeInBothRegions(request, kv, '/oauth/revoke/')
}

/**
 * Introspect token — try US first, then EU.
 * Unlike tryBothRegions, we check the response body: introspect returns
 * 200 {"active": false} for unknown tokens, so HTTP status alone isn't enough.
 */
export async function handleIntrospect(request: Request): Promise<Response> {
    const body = await request.text()
    const headers = new Headers(request.headers)
    headers.delete('host')
    headers.delete('content-length')

    const usResponse = await fetch(new URL('/oauth/introspect/', POSTHOG_US_BASE_URL).toString(), {
        method: 'POST',
        headers,
        body,
    })

    if (usResponse.ok) {
        const usData = await usResponse.json<Record<string, unknown>>()
        if (usData.active === true) {
            return new Response(JSON.stringify(usData), {
                status: 200,
                headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
            })
        }
    }

    const euHeaders = new Headers(request.headers)
    euHeaders.delete('host')
    euHeaders.delete('content-length')

    const euResponse = await fetch(new URL('/oauth/introspect/', POSTHOG_EU_BASE_URL).toString(), {
        method: 'POST',
        headers: euHeaders,
        body,
    })

    return euResponse
}

/**
 * UserInfo — try both regions with the Bearer token.
 */
export async function handleUserInfo(request: Request): Promise<Response> {
    const { response } = await tryBothRegions(request, '/oauth/userinfo/')
    return response
}

/**
 * JWKS — this proxy's signing keys, plus the regional ones.
 *
 * The regional keys stay published because the regional servers also sign the ID-JAG access
 * tokens (`at+jwt`) clients receive through this proxy. Key ids differ, so a verifier selects
 * the right key on its own.
 */
export async function handleJwks(request: Request, _kv: KVNamespace, env: SigningKeyEnv): Promise<Response> {
    const cached = cachedJwks && cachedJwks.cachedUntil > Date.now() ? cachedJwks.body : null
    if (cached) {
        return jwksResponse(cached)
    }

    const [proxyKeys, ...regional] = await Promise.all([
        proxyJwks(env),
        regionalKeys(request, 'us'),
        regionalKeys(request, 'eu'),
    ])

    // A relying party verifying an ID token this worker issued needs no regional key, so failing
    // the whole document would break that verification for as long as both regions are down.
    if (proxyKeys.length === 0 && regional.every((keys) => keys.length === 0)) {
        return new Response(JSON.stringify({ error: 'server_error' }), {
            status: 502,
            headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
        })
    }

    const body = JSON.stringify({ keys: dedupeByKid([...proxyKeys, ...regional.flat()]) })

    // A document missing a region's keys leaves tokens from that region unverifiable, so it is
    // served once but never held: the next request retries the region that failed.
    const complete = regional.every((keys) => keys.length > 0)
    if (complete) {
        cachedJwks = { body, cachedUntil: Date.now() + JWKS_CACHE_TTL_MS }
    }

    return jwksResponse(body, complete)
}

/** A region that is unreachable contributes nothing rather than failing the whole document. */
async function regionalKeys(request: Request, region: Region): Promise<unknown[]> {
    try {
        const response = await proxyToRegion(request, region, '/.well-known/jwks.json')
        if (response.ok) {
            const body = (await response.json()) as { keys?: unknown }
            // A non-array `keys` passes the emptiness check in `handleJwks` on its own length,
            // which would publish and cache it as a key.
            return Array.isArray(body.keys) ? body.keys : []
        }
        console.error(JSON.stringify({ handler: 'jwks', region, status: response.status }))
    } catch {
        console.error(JSON.stringify({ handler: 'jwks', region, error: 'unreachable' }))
    }

    return []
}

function dedupeByKid(keys: unknown[]): unknown[] {
    const seen = new Set<string>()
    return keys.filter((key) => {
        const kid = (key as { kid?: string }).kid
        if (!kid || seen.has(kid)) {
            return !kid
        }
        seen.add(kid)
        return true
    })
}

function jwksResponse(body: string, complete = true): Response {
    return new Response(body, {
        headers: {
            'Content-Type': 'application/json',
            'Cache-Control': complete ? `public, max-age=${JWKS_CACHE_TTL_MS / 1000}` : 'no-store',
            'Access-Control-Allow-Origin': '*',
        },
    })
}

async function revokeInBothRegions(request: Request, kv: KVNamespace, path: string): Promise<Response> {
    let body = await request.text()
    const headers = new Headers(request.headers)

    const contentType = request.headers.get('content-type') || ''
    let clientId: string | null = null
    let token: string | null = null

    if (contentType.includes('application/json')) {
        try {
            const json = JSON.parse(body) as Record<string, unknown>
            clientId = (json.client_id as string) || null
            token = typeof json.token === 'string' ? json.token : null
        } catch {
            return errorResponse({ error: 'invalid_request', error_description: 'Malformed JSON body' })
        }
    } else {
        const params = new URLSearchParams(body)
        token = params.get('token')
        const basic = params.get('client_id') ? null : basicCredentials(headers.get('authorization'))
        clientId = params.get('client_id') ?? basic?.clientId ?? null
        // The client_id and secret rewrite only reads the body, so Basic credentials move there for both regions.
        if (basic && (await getClientMapping(kv, basic.clientId))) {
            params.set('client_id', basic.clientId)
            params.set('client_secret', basic.clientSecret)
            body = params.toString()
            headers.delete('authorization')
            headers.delete('content-length')
        }
    }

    const rebuild = (): Request =>
        new Request(request.url, {
            method: request.method,
            headers,
            body,
        })

    const mapping = clientId ? await getClientMapping(kv, clientId) : null

    const revokeIn = (region: Region): Promise<Response> => {
        const rewrite = mapping ? resolveMappingRewrite(mapping, region) : null
        if (clientId && rewrite) {
            return proxyPostWithClientId(
                rebuild(),
                region,
                path,
                clientId,
                rewrite.regionalClientId,
                undefined,
                rewrite.clientSecretRewrite
            )
        }
        return proxyToRegion(rebuild(), region, path)
    }

    if (!mapping) {
        const recorded = token ? await getRefreshRoute(kv, token) : null
        if (recorded) {
            return revokeIn(recorded)
        }
    } else {
        // US holds the credentials the client was given, so a client US rejects never reaches EU,
        // where the proxy would substitute the EU secret for a retired one.
        const us = await revokeIn('us')
        return us.status === 401 ? us : pickRevokeResponse(us, await revokeIn('eu'), true)
    }

    // A region answers 200 for a token it never issued (RFC 7009 §2.2), so no region hint or
    // first success proves the token is gone: only the issuing region can revoke it.
    const [us, eu] = await Promise.all([revokeIn('us'), revokeIn('eu')])
    return pickRevokeResponse(us, eu, false)
}

function basicCredentials(header: string | null): { clientId: string; clientSecret: string } | null {
    if (!header?.toLowerCase().startsWith('basic ')) {
        return null
    }
    try {
        const decoded = atob(header.slice(6).trim())
        const separator = decoded.indexOf(':')
        if (separator < 0) {
            return null
        }
        return {
            clientId: decodeURIComponent(decoded.slice(0, separator)),
            clientSecret: decodeURIComponent(decoded.slice(separator + 1)),
        }
    } catch {
        return null
    }
}

// A region that answers 429 or 5xx may still hold the token, so its error wins over a 200 and the client retries.
// Both regions know a mapped client, so any rejection means its token may still be live there. For any other
// client, only 401 says the client is not registered in that region.
function pickRevokeResponse(us: Response, eu: Response, mapped: boolean): Response {
    const unavailable = [us, eu].find((response) => response.status === 429 || response.status >= 500)
    if (unavailable) {
        return unavailable
    }
    const rejected = [us, eu].find((response) => !response.ok && (mapped || response.status !== 401))
    if (rejected) {
        return rejected
    }
    return us.ok ? us : eu.ok ? eu : preferClientError(us, eu)
}
