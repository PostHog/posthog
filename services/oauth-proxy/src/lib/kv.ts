import type { Region } from './constants'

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
const COMPLETED_FLOW_PREFIX = 'completed_flow:'
const CODE_ROUTE_PREFIX = 'code_route:'

const REGION_SELECTION_TTL = 3600
const CALLBACK_TTL = 3600
const PENDING_CALLBACK_TTL = 3600
// KV refuses an absolute expiration closer than this, in seconds.
export const MIN_PENDING_CALLBACK_LIFETIME = 60
// Regional servers expire authorization codes after 5 minutes (AUTHORIZATION_CODE_EXPIRE_SECONDS).
const CODE_ROUTE_TTL = 600

// Cloudflare KV caps key names at 512 bytes. Callers may pass opaque values
// (notably the OAuth `state` parameter) that exceed that limit, so we derive
// a bounded cache key via SHA-256 before hitting KV.
export async function hashKey(raw: string): Promise<string> {
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(raw))
    return Array.from(new Uint8Array(digest))
        .map((b) => b.toString(16).padStart(2, '0'))
        .join('')
}

export async function getClientMapping(kv: KVNamespace, proxyClientId: string): Promise<ClientMapping | null> {
    const data = await kv.get(`${CLIENT_PREFIX}${proxyClientId}`, 'json')
    return data as ClientMapping | null
}

export async function putClientMapping(kv: KVNamespace, proxyClientId: string, mapping: ClientMapping): Promise<void> {
    await kv.put(`${CLIENT_PREFIX}${proxyClientId}`, JSON.stringify(mapping))
}

export async function getRegionSelection(kv: KVNamespace, key: string): Promise<Region | null> {
    const data = await kv.get(`${REGION_PREFIX}${await hashKey(key)}`)
    if (data === 'us' || data === 'eu') {
        return data
    }
    return null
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
    flow_id?: string
    /** Epoch seconds. A switch copies it, so moving a flow to another region never extends its life. */
    expires_at?: number
}

export function newPendingCallbackExpiry(): number {
    return Math.floor(Date.now() / 1000) + PENDING_CALLBACK_TTL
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
    const expiresAt = record.expires_at ?? newPendingCallbackExpiry()
    await kv.put(await pendingCallbackKey(callbackPath, nonce), JSON.stringify({ ...record, expires_at: expiresAt }), {
        expiration: expiresAt,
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

// Outlives every record of the flow, since none lives longer than PENDING_CALLBACK_TTL.
export async function markFlowCompleted(kv: KVNamespace, flowId: string): Promise<void> {
    await kv.put(`${COMPLETED_FLOW_PREFIX}${await hashKey(flowId)}`, '1', { expirationTtl: PENDING_CALLBACK_TTL })
}

export async function isFlowCompleted(kv: KVNamespace, flowId: string): Promise<boolean> {
    return (await kv.get(`${COMPLETED_FLOW_PREFIX}${await hashKey(flowId)}`)) !== null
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
    if (
        data &&
        (data.region === 'us' || data.region === 'eu') &&
        typeof data.redirect_uri === 'string' &&
        typeof data.client_id === 'string'
    ) {
        return data
    }
    return null
}
