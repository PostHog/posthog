import { POSTHOG_EU_BASE_URL, POSTHOG_US_BASE_URL, type Region } from '@/lib/constants'
import { type SigningKeyEnv, proxyJwks } from '@/lib/idtoken'
import { getClientMapping, getRefreshRoute, resolveMappingRewrite } from '@/lib/kv'
import { preferClientError, proxyPostWithClientId, proxyToRegion, tryBothRegions } from '@/lib/proxy'
import { duplicateParamError, errorResponse, findDuplicateParam } from '@/lib/validation'

/**
 * Passthrough handlers for OAuth endpoints that simply need to reach the correct region.
 */

// Every relying party fetches this on its first ID token verification. Signing keys rotate in months.
const JWKS_CACHE_TTL_MS = 600 * 1000

let cachedJwks: { body: string; cachedUntil: number } | null = null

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
    let hasSecret = false

    if (contentType.includes('application/json')) {
        try {
            const json = JSON.parse(body) as Record<string, unknown>
            clientId = (json.client_id as string) || null
            token = typeof json.token === 'string' ? json.token : null
            hasSecret = typeof json.client_secret === 'string'
        } catch {
            return errorResponse({ error: 'invalid_request', error_description: 'Malformed JSON body' })
        }
    } else {
        const params = new URLSearchParams(body)
        // The proxy routes on the first value and a region reads the last, so a repeat could split them.
        const duplicate = findDuplicateParam(params, ['token', 'client_id', 'client_secret'])
        if (duplicate) {
            return errorResponse(duplicateParamError(duplicate))
        }
        token = params.get('token')
        const basic = basicCredentials(headers.get('authorization'))
        if (basic && params.has('client_id') && params.get('client_id') !== basic.clientId) {
            return errorResponse({ error: 'invalid_request', error_description: 'Conflicting client_id' })
        }
        clientId = params.get('client_id') ?? basic?.clientId ?? null
        // The client_id and secret rewrite only reads the body, so Basic credentials move there for both regions.
        if (basic && (await getClientMapping(kv, basic.clientId))) {
            params.set('client_id', basic.clientId)
            params.set('client_secret', basic.clientSecret)
            body = params.toString()
            headers.delete('authorization')
            headers.delete('content-length')
        }
        hasSecret = Boolean(params.get('client_secret') || basic)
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
    } else if (hasSecret) {
        // The proxy swaps in the EU secret for the US one, so only a client US accepts may reach EU.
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
// A region deletes a registration only once it holds no live token, so a 401 there is safe to ignore, unless
// the proxy substituted a secret that region may reject while the token is still live.
function pickRevokeResponse(us: Response, eu: Response, substitutedSecret: boolean): Response {
    const unavailable = [us, eu].find((response) => response.status === 429 || response.status >= 500)
    if (unavailable) {
        return unavailable
    }
    const rejected = [us, eu].find((response) => !response.ok && (substitutedSecret || response.status !== 401))
    if (rejected) {
        return rejected
    }
    return us.ok ? us : eu.ok ? eu : preferClientError(us, eu)
}
