import {
    OAUTH_ACCESS_TOKEN_PREFIX,
    POSTHOG_EU_BASE_URL,
    POSTHOG_US_BASE_URL,
    type Region,
    regionTag,
} from '@/lib/constants'
import { type SigningKeyEnv, proxyJwks } from '@/lib/idtoken'
import { proxyToIssuingRegion, revokedTokenRegion, tokenTag } from '@/lib/issuing-region'
import { getClientMapping, getRegionSelection } from '@/lib/kv'
import { proxyPostWithClientId, proxyToRegion, tryBothRegions } from '@/lib/proxy'
import { errorResponse } from '@/lib/validation'

/**
 * Passthrough handlers for OAuth endpoints that simply need to reach the correct region.
 */

// Every relying party fetches this on its first ID token verification. Signing keys rotate in months.
const JWKS_CACHE_TTL_MS = 600 * 1000

let cachedJwks: { body: string; cachedUntil: number } | null = null

/**
 * Revoke token — route to the region that issued the token when its tag or refresh record names one,
 * otherwise by client_id, with a fallback to try-both.
 */
export async function handleRevoke(request: Request, kv: KVNamespace): Promise<Response> {
    const body = await request.text()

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
        clientId = params.get('client_id')
        token = params.get('token')
    }

    const rebuild = (): Request =>
        new Request(request.url, {
            method: request.method,
            headers: request.headers,
            body,
        })

    const issuing = token ? await revokedTokenRegion(kv, token) : null
    if (issuing) {
        const response = await proxyToIssuingRegion(rebuild(), kv, clientId, issuing.region, '/oauth/revoke/')
        console.info(
            JSON.stringify({
                handler: 'revoke',
                client_id_prefix: clientId?.slice(0, 8) ?? 'none',
                region_source: issuing.source,
                region: issuing.region,
                status: response.status,
            })
        )
        return response
    }

    return routeByClientId(rebuild, kv, clientId, '/oauth/revoke/')
}

/**
 * Introspect token — try US first, then EU.
 * Unlike tryBothRegions, we check the response body: introspect returns
 * 200 {"active": false} for unknown tokens, so HTTP status alone isn't enough.
 */
export async function handleIntrospect(request: Request): Promise<Response> {
    const body = await request.text()

    const tagged = tokenTag(new URLSearchParams(body).get('token'))
    if (tagged) {
        const response = await proxyToRegion(
            new Request(request.url, { method: request.method, headers: request.headers, body }),
            tagged,
            '/oauth/introspect/'
        )
        console.info(
            JSON.stringify({ handler: 'introspect', region_source: 'tag', region: tagged, status: response.status })
        )
        return response
    }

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
    const bearer = request.headers.get('authorization')?.match(/^Bearer\s+(\S+)$/i)?.[1] ?? null
    const tagged = regionTag(bearer, OAUTH_ACCESS_TOKEN_PREFIX)
    if (tagged) {
        const response = await proxyToRegion(request, tagged, '/oauth/userinfo/')
        console.info(
            JSON.stringify({ handler: 'userinfo', region_source: 'tag', region: tagged, status: response.status })
        )
        return response
    }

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

async function routeByClientId(
    rebuild: () => Request,
    kv: KVNamespace,
    clientId: string | null,
    path: string
): Promise<Response> {
    if (clientId) {
        const region = await getRegionSelection(kv, clientId)
        if (region) {
            const mapping = await getClientMapping(kv, clientId)
            if (mapping) {
                const regionalClientId = region === 'eu' ? mapping.eu_client_id : mapping.us_client_id
                if (regionalClientId) {
                    return proxyPostWithClientId(rebuild(), region, path, clientId, regionalClientId)
                }
            }
        }
    }

    const { response } = await tryBothRegions(rebuild(), path)
    return response
}
