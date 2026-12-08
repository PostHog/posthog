import { base64url } from 'jose'

import { type Region, isRegion } from './constants'

export interface ClientMapping {
    us_client_id: string
    eu_client_id: string
    us_client_secret?: string
    eu_client_secret?: string
    redirect_uris?: string[]
    created_at: number
}

const CLIENT_PREFIX = 'client:'
const REGION_PREFIX = 'region:'
const CALLBACK_PREFIX = 'callback:'
const PENDING_CALLBACK_PREFIX = 'pending_callback:'
const CODE_ROUTE_PREFIX = 'code_route:'
const PKCE_ROUTE_PREFIX = 'pkce_route:'
const REFRESH_ROUTE_PREFIX = 'refresh_route:'

const REGION_SELECTION_TTL = 3600
const CALLBACK_TTL = 3600
const PENDING_CALLBACK_TTL = 3600
// Regional servers expire authorization codes after 5 minutes (AUTHORIZATION_CODE_EXPIRE_SECONDS).
const CODE_ROUTE_TTL = 600
// Written at authorize, before login and consent, so it must outlive that step and not only the code.
export const PKCE_ROUTE_TTL = 3600
// A regional server deletes a refresh token only once its access token has been expired for
// REFRESH_TOKEN_EXPIRE_SECONDS plus OAUTH_EXPIRED_TOKEN_RETENTION_PERIOD (products/growth/dags/oauth.py).
const REFRESH_ROUTE_TTL = 60 * 60 * 24 * 90

// Cloudflare KV caps key names at 512 bytes. Callers may pass opaque values
// (notably the OAuth `state` parameter) that exceed that limit, so we derive
// a bounded cache key via SHA-256 before hitting KV.
export async function hashKey(raw: string): Promise<string> {
    return Array.from(await sha256(raw))
        .map((b) => b.toString(16).padStart(2, '0'))
        .join('')
}

async function sha256(raw: string): Promise<Uint8Array> {
    return new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(raw)))
}

export async function getClientMapping(kv: KVNamespace, proxyClientId: string): Promise<ClientMapping | null> {
    const key = `${CLIENT_PREFIX}${proxyClientId}`
    // A key over the KV limit makes `get` throw, and no client_id a region issues at registration is that long.
    if (new TextEncoder().encode(key).length > 512) {
        return null
    }
    const data = await kv.get(key, 'json')
    return data as ClientMapping | null
}

export async function putClientMapping(kv: KVNamespace, proxyClientId: string, mapping: ClientMapping): Promise<void> {
    await kv.put(`${CLIENT_PREFIX}${proxyClientId}`, JSON.stringify(mapping))
}

export async function getRegionSelection(kv: KVNamespace, key: string): Promise<Region | null> {
    const data = await kv.get(`${REGION_PREFIX}${await hashKey(key)}`)
    return isRegion(data) ? data : null
}

export async function putRegionSelection(kv: KVNamespace, key: string, region: Region): Promise<void> {
    await kv.put(`${REGION_PREFIX}${await hashKey(key)}`, region, {
        expirationTtl: REGION_SELECTION_TTL,
    })
}

export async function putCallbackRedirectUri(kv: KVNamespace, key: string, redirectUri: string): Promise<void> {
    await kv.put(`${CALLBACK_PREFIX}${await hashKey(key)}`, redirectUri, { expirationTtl: CALLBACK_TTL })
}

export async function getCallbackRedirectUri(kv: KVNamespace, key: string): Promise<string | null> {
    return kv.get(`${CALLBACK_PREFIX}${await hashKey(key)}`)
}

export interface PendingCallback {
    redirect_uri: string
    state: string | null
    region?: Region
    client_id?: string
}

// The key includes the client's callback path, so a code that a region delivers on another
// client's path never finds this record.
async function pendingCallbackKey(callbackPath: string, nonce: string): Promise<string> {
    return `${PENDING_CALLBACK_PREFIX}${await hashKey(`${callbackPath}\n${nonce}`)}`
}

export async function putPendingCallback(
    kv: KVNamespace,
    callbackPath: string,
    nonce: string,
    record: PendingCallback
): Promise<void> {
    await kv.put(await pendingCallbackKey(callbackPath, nonce), JSON.stringify(record), {
        expirationTtl: PENDING_CALLBACK_TTL,
    })
}

export async function getPendingCallback(
    kv: KVNamespace,
    callbackPath: string,
    nonce: string
): Promise<PendingCallback | null> {
    const data = await kv.get(await pendingCallbackKey(callbackPath, nonce), 'json')
    return data as PendingCallback | null
}

export async function deletePendingCallback(kv: KVNamespace, callbackPath: string, nonce: string): Promise<void> {
    await kv.delete(await pendingCallbackKey(callbackPath, nonce))
}

export function regionalClientIdFor(mapping: ClientMapping, region: Region): string {
    return region === 'eu' ? mapping.eu_client_id : mapping.us_client_id
}

/**
 * Derive the regional client_id and optional client_secret rewrite for a given
 * region from a client mapping. Returns null if the mapping has no client_id
 * for the requested region.
 */
export function resolveMappingRewrite(
    mapping: ClientMapping,
    region: Region
): { regionalClientId: string; clientSecretRewrite?: { from: string; to: string } } | null {
    const regionalClientId = regionalClientIdFor(mapping, region)
    if (!regionalClientId) {
        return null
    }

    const proxySecret = mapping.us_client_secret
    const regionalSecret = region === 'eu' ? mapping.eu_client_secret : mapping.us_client_secret
    let clientSecretRewrite: { from: string; to: string } | undefined
    if (proxySecret && regionalSecret && proxySecret !== regionalSecret) {
        clientSecretRewrite = { from: proxySecret, to: regionalSecret }
    }

    return { regionalClientId, clientSecretRewrite }
}

/**
 * Where one authorization code was issued, recorded when the proxy forwards the callback.
 *
 * The region selection keyed by `client_id` is shared by every user of a client, so with a
 * client that many users share (one registration per integration rather than per user) a
 * second user's authorize overwrites the first user's region before their code is exchanged.
 * Keying by the code itself routes each exchange to the region that issued it.
 */
export interface CodeRoute {
    region: Region
    redirect_uri: string
    client_id: string
}

export async function putCodeRoute(kv: KVNamespace, code: string, route: CodeRoute): Promise<void> {
    await kv.put(`${CODE_ROUTE_PREFIX}${await hashKey(code)}`, JSON.stringify(route), {
        expirationTtl: CODE_ROUTE_TTL,
    })
}

export async function getCodeRoute(kv: KVNamespace, code: string): Promise<CodeRoute | null> {
    const data = (await kv.get(`${CODE_ROUTE_PREFIX}${await hashKey(code)}`, 'json')) as CodeRoute | null
    if (data && isRegion(data.region) && typeof data.redirect_uri === 'string' && typeof data.client_id === 'string') {
        return data
    }
    return null
}

/**
 * Where one flow was sent, for a client whose callback the proxy never sees (a CIMD client).
 * The region delivers that code straight to the client, so the token endpoint matches the flow by
 * its PKCE verifier, which only the client that started the flow can present.
 */
async function pkceRouteKey(clientId: string, codeChallenge: string): Promise<string> {
    return `${PKCE_ROUTE_PREFIX}${await hashKey(`${clientId}\n${codeChallenge}`)}`
}

interface PkceRoute {
    region: Region
    owner: string
}

/** The challenge travels in the authorize URL, so only the browser that started a flow may move it. */
export async function putPkceRoute(
    kv: KVNamespace,
    clientId: string,
    codeChallenge: string,
    region: Region,
    owner: string
): Promise<boolean> {
    const key = await pkceRouteKey(clientId, codeChallenge)
    const ownerHash = await hashKey(owner)
    const existing = (await kv.get(key, 'json')) as PkceRoute | null
    if (existing && existing.owner !== ownerHash) {
        return false
    }
    await kv.put(key, JSON.stringify({ region, owner: ownerHash }), { expirationTtl: PKCE_ROUTE_TTL })
    return true
}

export async function getPkceRoute(kv: KVNamespace, clientId: string, codeVerifier: string): Promise<Region | null> {
    const key = await pkceRouteKey(clientId, base64url.encode(await sha256(codeVerifier)))
    const region = ((await kv.get(key, 'json')) as PkceRoute | null)?.region
    return isRegion(region) ? region : null
}

export async function putRefreshRoute(kv: KVNamespace, refreshToken: string, region: Region): Promise<void> {
    await kv.put(`${REFRESH_ROUTE_PREFIX}${await hashKey(refreshToken)}`, region, {
        expirationTtl: REFRESH_ROUTE_TTL,
    })
}

export async function getRefreshRoute(kv: KVNamespace, refreshToken: string): Promise<Region | null> {
    const data = await kv.get(`${REFRESH_ROUTE_PREFIX}${await hashKey(refreshToken)}`)
    return isRegion(data) ? data : null
}
