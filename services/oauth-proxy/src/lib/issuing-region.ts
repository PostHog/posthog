import {
    OAUTH_ACCESS_TOKEN_PREFIX,
    OAUTH_REFRESH_TOKEN_PREFIX,
    type Region,
    clientCallbackUrl,
    proxyOrigin,
    regionTag,
} from '@/lib/constants'
import { getCallbackRedirectUri, getClientMapping, getRefreshRoute, resolveMappingRewrite } from '@/lib/kv'
import { proxyPostWithClientId, proxyToRegion } from '@/lib/proxy'

export interface IssuingRegion {
    region: Region
    source: 'tag' | 'refresh_token'
}

export async function refreshTokenRegion(kv: KVNamespace, refreshToken: string): Promise<IssuingRegion | null> {
    const tagged = regionTag(refreshToken, OAUTH_REFRESH_TOKEN_PREFIX)
    if (tagged) {
        return { region: tagged, source: 'tag' }
    }
    const recorded = await getRefreshRoute(kv, refreshToken)
    return recorded ? { region: recorded, source: 'refresh_token' } : null
}

export function tokenTag(token: string | null): Region | null {
    return regionTag(token, OAUTH_ACCESS_TOKEN_PREFIX) ?? regionTag(token, OAUTH_REFRESH_TOKEN_PREFIX)
}

export async function revokedTokenRegion(kv: KVNamespace, token: string): Promise<IssuingRegion | null> {
    const accessTag = regionTag(token, OAUTH_ACCESS_TOKEN_PREFIX)
    return accessTag ? { region: accessTag, source: 'tag' } : refreshTokenRegion(kv, token)
}

export function proxyWithRewrite(
    request: Request,
    region: Region,
    path: string,
    proxyClientId: string,
    rewrite: NonNullable<ReturnType<typeof resolveMappingRewrite>>,
    interceptedRedirectUri: string | null
): Promise<Response> {
    const redirectUriRewrite = interceptedRedirectUri
        ? { from: interceptedRedirectUri, to: clientCallbackUrl(proxyOrigin(request), rewrite.regionalClientId) }
        : undefined
    return proxyPostWithClientId(
        request,
        region,
        path,
        proxyClientId,
        rewrite.regionalClientId,
        redirectUriRewrite,
        rewrite.clientSecretRewrite
    )
}

export async function proxyToIssuingRegion(
    request: Request,
    kv: KVNamespace,
    clientId: string | null,
    region: Region,
    path: string
): Promise<Response> {
    const mapping = clientId ? await getClientMapping(kv, clientId) : null
    if (!clientId || !mapping) {
        return proxyToRegion(request, region, path)
    }
    const rewrite = resolveMappingRewrite(mapping, region)
    if (!rewrite) {
        return new Response(
            JSON.stringify({ error: 'invalid_grant', error_description: 'This grant was not issued to this client' }),
            { status: 400, headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' } }
        )
    }
    return proxyWithRewrite(request, region, path, clientId, rewrite, await getCallbackRedirectUri(kv, clientId))
}
