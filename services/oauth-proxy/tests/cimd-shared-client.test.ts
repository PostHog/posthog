import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import worker, { type Env } from '@/index'
import type { Region } from '@/lib/constants'

import { base57, createInMemoryKV } from './helpers'

// claude.ai's client metadata document names one client_id for all of its users.
const CLIENT_ID = 'https://claude.ai/oauth/mcp-oauth-client-metadata'
const REDIRECT_URI = 'https://claude.ai/api/mcp/auth_callback'

type BodyFormat = 'form' | 'json'

async function s256(verifier: string): Promise<string> {
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier))
    return Buffer.from(digest).toString('base64url')
}

function basicAuthClientId(authorization: string | null): string | null {
    if (!authorization?.startsWith('Basic ')) {
        return null
    }
    const [clientId] = atob(authorization.slice('Basic '.length)).split(':')
    return clientId ? decodeURIComponent(clientId) : null
}

interface IssuedCode {
    clientId: string | null
    redirectUri: string | null
    codeChallenge: string | null
}

class RegionalServers {
    readonly tokenCalls: { region: Region; credential: string | null }[] = []
    readonly passthroughCalls: { path: string; region: Region; token: string | null }[] = []
    readonly unreachable = new Set<Region>()
    tagsCredentials = true
    private readonly codes: Record<Region, Map<string, IssuedCode>> = { us: new Map(), eu: new Map() }
    private readonly refreshTokens: Record<Region, Set<string>> = { us: new Set(), eu: new Set() }
    private readonly accessTokens: Record<Region, Set<string>> = { us: new Set(), eu: new Set() }

    consent(regionalAuthorizeUrl: string): { region: Region; code: string } {
        const url = new URL(regionalAuthorizeUrl)
        const region: Region = url.hostname === 'eu.posthog.com' ? 'eu' : 'us'
        const code = this.tagsCredentials ? `${region}${base57(44)}` : crypto.randomUUID()
        this.codes[region].set(code, {
            clientId: url.searchParams.get('client_id'),
            redirectUri: url.searchParams.get('redirect_uri'),
            codeChallenge: url.searchParams.get('code_challenge'),
        })
        return { region, code }
    }

    issueRefreshToken(
        region: Region,
        refreshToken = this.tagsCredentials ? `phr_${region}${base57(44)}` : `phr_${base57(44)}`
    ): string {
        this.refreshTokens[region].add(refreshToken)
        return refreshToken
    }

    issueAccessToken(region: Region): string {
        const accessToken = this.tagsCredentials ? `pha_${region}${base57(44)}` : `pha_${base57(44)}`
        this.accessTokens[region].add(accessToken)
        return accessToken
    }

    regionsThatSaw(credential: string): Region[] {
        return this.tokenCalls.filter((call) => call.credential === credential).map((call) => call.region)
    }

    fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
        const url = new URL(input instanceof Request ? input.url : String(input))
        const region: Region = url.hostname === 'eu.posthog.com' ? 'eu' : 'us'
        const text = input instanceof Request ? await input.text() : await new Response(init?.body).text()
        const headers = new Headers(input instanceof Request ? input.headers : init?.headers)
        const body = new URLSearchParams(
            headers.get('content-type')?.includes('application/json')
                ? (JSON.parse(text) as Record<string, string>)
                : text
        )
        if (url.pathname === '/oauth/revoke/') {
            return this.revoke(region, body.get('token'))
        }
        if (url.pathname === '/oauth/introspect/') {
            return this.introspect(region, body.get('token'))
        }
        if (url.pathname === '/oauth/userinfo/') {
            return this.userinfo(region, headers.get('authorization')?.replace(/^Bearer /, '') ?? null)
        }
        expect(url.pathname).toBe('/oauth/token/')
        const grantType = body.get('grant_type')
        const credential = body.get(grantType === 'refresh_token' ? 'refresh_token' : 'code')
        this.tokenCalls.push({ region, credential })
        if (this.unreachable.has(region)) {
            throw new TypeError('fetch failed')
        }

        const clientId = body.get('client_id') ?? basicAuthClientId(headers.get('authorization'))
        const accepted =
            grantType === 'refresh_token'
                ? clientId === CLIENT_ID && this.refreshTokens[region].has(credential ?? '')
                : await this.redeemCode(region, body)
        if (!accepted) {
            return Response.json({ error: 'invalid_grant' }, { status: 400 })
        }
        return Response.json({
            access_token: this.issueAccessToken(region),
            // A CIMD client's refresh token does not rotate (rotate_refresh_token in posthog/api/oauth/views.py).
            refresh_token: grantType === 'refresh_token' ? credential : this.issueRefreshToken(region),
            token_type: 'Bearer',
            posthog_region: region,
        })
    }

    // RFC 7009 answers 200 whether or not the region knew the token.
    private revoke(region: Region, token: string | null): Response {
        this.passthroughCalls.push({ path: '/oauth/revoke/', region, token })
        this.refreshTokens[region].delete(token ?? '')
        this.accessTokens[region].delete(token ?? '')
        return new Response(null, { status: 200 })
    }

    private introspect(region: Region, token: string | null): Response {
        this.passthroughCalls.push({ path: '/oauth/introspect/', region, token })
        return Response.json({
            active: this.accessTokens[region].has(token ?? '') || this.refreshTokens[region].has(token ?? ''),
        })
    }

    private userinfo(region: Region, token: string | null): Response {
        this.passthroughCalls.push({ path: '/oauth/userinfo/', region, token })
        return this.accessTokens[region].has(token ?? '')
            ? Response.json({ sub: 'user' })
            : Response.json({ error: 'invalid_token' }, { status: 401 })
    }

    private async redeemCode(region: Region, body: URLSearchParams): Promise<boolean> {
        const code = body.get('code')
        const grant = code ? this.codes[region].get(code) : undefined
        const verifier = body.get('code_verifier')
        if (
            !grant ||
            !verifier ||
            grant.clientId !== body.get('client_id') ||
            grant.redirectUri !== body.get('redirect_uri') ||
            grant.codeChallenge !== (await s256(verifier))
        ) {
            return false
        }
        this.codes[region].delete(code!)
        return true
    }
}

interface Connect {
    region: Region
    code: string
    verifier: string
}

let env: Env
let regions: RegionalServers

async function authorize(region: Region, codeChallenge: string): Promise<string> {
    const url = new URL('https://oauth.posthog.com/oauth/authorize/')
    url.search = new URLSearchParams({
        client_id: CLIENT_ID,
        redirect_uri: REDIRECT_URI,
        response_type: 'code',
        code_challenge: codeChallenge,
        code_challenge_method: 'S256',
        state: crypto.randomUUID(),
        resource: 'https://mcp.posthog.com/',
    }).toString()

    const response = await worker.fetch(new Request(url, { headers: { Cookie: `ph_authenticated_${region}=1` } }), env)
    expect(response.status).toBe(302)
    return response.headers.get('location')!
}

function newVerifier(): string {
    return `${crypto.randomUUID()}${crypto.randomUUID()}`
}

async function startConnect(region: Region): Promise<Connect> {
    const verifier = newVerifier()
    const regionalAuthorize = await authorize(region, await s256(verifier))
    expect(new URL(regionalAuthorize).searchParams.get('redirect_uri')).toBe(REDIRECT_URI)

    const { code } = regions.consent(regionalAuthorize)
    return { region, code, verifier }
}

function tokenRequest(params: Record<string, string>, format: BodyFormat): Promise<Response> {
    const fields = { client_id: CLIENT_ID, ...params }
    return worker.fetch(
        new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: {
                'Content-Type': format === 'json' ? 'application/json' : 'application/x-www-form-urlencoded',
            },
            body: format === 'json' ? JSON.stringify(fields) : new URLSearchParams(fields).toString(),
        }),
        env
    )
}

function exchange(connect: Connect, format: BodyFormat = 'form'): Promise<Response> {
    return tokenRequest(
        {
            grant_type: 'authorization_code',
            code: connect.code,
            redirect_uri: REDIRECT_URI,
            code_verifier: connect.verifier,
        },
        format
    )
}

function refresh(refreshToken: string, format: BodyFormat = 'form'): Promise<Response> {
    return tokenRequest({ grant_type: 'refresh_token', refresh_token: refreshToken }, format)
}

function revoke(token: string): Promise<Response> {
    return worker.fetch(
        new Request('https://oauth.posthog.com/oauth/revoke/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: new URLSearchParams({ client_id: CLIENT_ID, token }).toString(),
        }),
        env
    )
}

function introspect(token: string): Promise<Response> {
    return worker.fetch(
        new Request('https://oauth.posthog.com/oauth/introspect/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: new URLSearchParams({ token }).toString(),
        }),
        env
    )
}

function userinfo(accessToken: string): Promise<Response> {
    return worker.fetch(
        new Request('https://oauth.posthog.com/oauth/userinfo/', {
            headers: { Authorization: `Bearer ${accessToken}` },
        }),
        env
    )
}

async function refreshTokenIssuedBy(response: Response, region: Region): Promise<string> {
    expect(response.status).toBe(200)
    const payload = (await response.json()) as Record<string, string>
    expect(payload.posthog_region).toBe(region)
    return payload.refresh_token!
}

beforeEach(() => {
    env = { AUTH_KV: createInMemoryKV() }
    regions = new RegionalServers()
    vi.stubGlobal('fetch', regions.fetch)
})

afterEach(() => {
    vi.unstubAllGlobals()
})

describe('a CIMD client shared by users in both regions', () => {
    it.each<{ scenario: string; starts: Region[] }>([
        { scenario: 'one EU user', starts: ['eu'] },
        { scenario: 'an EU user, then a US user before the EU code is exchanged', starts: ['eu', 'us'] },
        { scenario: 'a US user, then an EU user before the US code is exchanged', starts: ['us', 'eu'] },
    ])(
        'sends each authorization code and refresh token only to the region that issued it: $scenario',
        async ({ starts }) => {
            const connects: Connect[] = []
            for (const region of starts) {
                connects.push(await startConnect(region))
            }

            const issued: { region: Region; refreshToken: string }[] = []
            for (const connect of connects) {
                issued.push({
                    region: connect.region,
                    refreshToken: await refreshTokenIssuedBy(await exchange(connect), connect.region),
                })
                expect(regions.regionsThatSaw(connect.code)).toEqual([connect.region])
            }

            for (const { region, refreshToken } of issued.reverse()) {
                await refreshTokenIssuedBy(await refresh(refreshToken), region)
                expect(regions.regionsThatSaw(refreshToken)).toEqual([region])
            }
        }
    )

    it('completes an EU code exchange and refresh while the US region is unreachable', async () => {
        const connect = await startConnect('eu')
        regions.unreachable.add('us')

        const refreshToken = await refreshTokenIssuedBy(await exchange(connect), 'eu')
        await refreshTokenIssuedBy(await refresh(refreshToken), 'eu')

        expect(regions.tokenCalls.map((call) => call.region)).toEqual(['eu', 'eu'])
    })

    it('records the region of an untagged refresh token it held no region for, then refreshes it only there', async () => {
        const unrecorded = regions.issueRefreshToken('eu', `phr_${base57(44)}`)

        await refreshTokenIssuedBy(await refresh(unrecorded), 'eu')
        await refreshTokenIssuedBy(await refresh(unrecorded), 'eu')

        expect(regions.regionsThatSaw(unrecorded)).toEqual(['us', 'eu', 'eu'])
    })

    it('sends a tagged code to its region when an earlier authorize with its challenge picked the other one', async () => {
        const verifier = newVerifier()
        const challenge = await s256(verifier)
        await authorize('us', challenge)
        const { code } = regions.consent(await authorize('eu', challenge))

        await refreshTokenIssuedBy(await exchange({ region: 'eu', code, verifier }), 'eu')

        expect(regions.regionsThatSaw(code)).toEqual(['eu'])
    })

    it('refreshes a tagged token only in its region when the proxy holds no record of it', async () => {
        const refreshToken = regions.issueRefreshToken('eu')

        await refreshTokenIssuedBy(await refresh(refreshToken), 'eu')

        expect(regions.regionsThatSaw(refreshToken)).toEqual(['eu'])
    })

    it.each<{ scenario: string; issue: () => Promise<string>; use: (token: string) => Promise<Response> }>([
        { scenario: 'a tagged refresh token', issue: async () => regions.issueRefreshToken('eu'), use: refresh },
        {
            scenario: 'an untagged refresh token with a recorded region',
            issue: async () => {
                const refreshToken = regions.issueRefreshToken('eu', `phr_${base57(44)}`)
                await refreshTokenIssuedBy(await refresh(refreshToken), 'eu')
                return refreshToken
            },
            use: refresh,
        },
        { scenario: 'a tagged access token', issue: async () => regions.issueAccessToken('eu'), use: userinfo },
    ])('revokes a token only in the region that issued it: $scenario', async ({ issue, use }) => {
        const token = await issue()

        expect((await revoke(token)).status).toBe(200)

        expect(regions.passthroughCalls).toEqual([{ path: '/oauth/revoke/', region: 'eu', token }])
        expect((await use(token)).ok).toBe(false)
    })

    it.each<{ scenario: string; issue: () => string; send: (token: string) => Promise<Response>; path: string }>([
        {
            scenario: 'userinfo for a tagged access token',
            issue: () => regions.issueAccessToken('eu'),
            send: userinfo,
            path: '/oauth/userinfo/',
        },
        {
            scenario: 'an introspection of a tagged access token',
            issue: () => regions.issueAccessToken('eu'),
            send: introspect,
            path: '/oauth/introspect/',
        },
        {
            scenario: 'an introspection of a tagged refresh token',
            issue: () => regions.issueRefreshToken('eu'),
            send: introspect,
            path: '/oauth/introspect/',
        },
    ])('asks only the issuing region for $scenario', async ({ issue, send, path }) => {
        const token = issue()

        const response = await send(token)

        expect(response.ok).toBe(true)
        expect(regions.passthroughCalls).toEqual([{ path, region: 'eu', token }])
    })

    it('reads no region from a refresh token that starts like a tag but has the untagged length', async () => {
        const untagged = regions.issueRefreshToken('us', `phr_eu${base57(42)}`)

        await refreshTokenIssuedBy(await refresh(untagged), 'us')

        expect(regions.regionsThatSaw(untagged)).toEqual(['us'])
    })

    it('keeps a code its region rejects out of the other region', async () => {
        const connect = await startConnect('eu')

        const response = await tokenRequest(
            {
                grant_type: 'authorization_code',
                code: connect.code,
                redirect_uri: 'https://claude.ai/other-callback',
                code_verifier: connect.verifier,
            },
            'form'
        )

        expect(response.status).toBe(400)
        expect(regions.regionsThatSaw(connect.code)).toEqual(['eu'])
    })

    it.each([
        { scenario: 'an untagged refresh token fails closed', tagsCredentials: false, status: 503 },
        { scenario: 'a tagged refresh token needs no record', tagsCredentials: true, status: 200 },
    ])(
        'answers a code exchange while refresh records cannot be written: $scenario',
        async ({ tagsCredentials, status }) => {
            regions.tagsCredentials = tagsCredentials
            const connect = await startConnect('eu')
            const put = vi.mocked(env.AUTH_KV.put)
            const store = put.getMockImplementation()!
            put.mockImplementation(async (key, ...rest) => {
                if (key.startsWith('refresh_route:')) {
                    throw new Error('KV write failed')
                }
                return store(key, ...rest)
            })

            const response = await exchange(connect)

            expect(response.status).toBe(status)
        }
    )

    it('reads the code and refresh token from a JSON body', async () => {
        const connect = await startConnect('eu')

        const refreshToken = await refreshTokenIssuedBy(await exchange(connect, 'json'), 'eu')
        await refreshTokenIssuedBy(await refresh(refreshToken, 'json'), 'eu')

        expect(regions.tokenCalls.map((call) => call.region)).toEqual(['eu', 'eu'])
    })

    it('refreshes a token sent with HTTP Basic client authentication only in the region that issued it', async () => {
        const refreshToken = await refreshTokenIssuedBy(await exchange(await startConnect('eu')), 'eu')

        const response = await worker.fetch(
            new Request('https://oauth.posthog.com/oauth/token/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/x-www-form-urlencoded',
                    Authorization: `Basic ${btoa(`${encodeURIComponent(CLIENT_ID)}:`)}`,
                },
                body: new URLSearchParams({ grant_type: 'refresh_token', refresh_token: refreshToken }).toString(),
            }),
            env
        )

        await refreshTokenIssuedBy(response, 'eu')
        expect(regions.regionsThatSaw(refreshToken)).toEqual(['eu'])
    })
})
