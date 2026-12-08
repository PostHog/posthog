import { SignJWT, decodeJwt, exportJWK, exportPKCS8, generateKeyPair } from 'jose'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { handleToken } from '@/handlers/token'
import { hashKey } from '@/lib/kv'

import { createMockKV, mockKVGet, mockKVGetValue } from './helpers'

const mockKV = createMockKV()

beforeEach(() => {
    vi.clearAllMocks()
})

describe('handleToken', () => {
    it('proxies to the correct region when region is stored in KV by client_id', async () => {
        const clientHash = await hashKey('proxy_client_123')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve('us')
            }
            if (key === 'client:proxy_client_123' && type === 'json') {
                return Promise.resolve({
                    us_client_id: 'us_real_id',
                    eu_client_id: 'eu_real_id',
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        vi.stubGlobal(
            'fetch',
            vi.fn().mockResolvedValue(
                new Response(
                    JSON.stringify({
                        access_token: 'pha_test_token',
                        token_type: 'bearer',
                    }),
                    { status: 200, headers: { 'Content-Type': 'application/json' } }
                )
            )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=authorization_code&code=test_code&client_id=proxy_client_123',
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        expect(response.status).toBe(200)
        expect(data.access_token).toBe('pha_test_token')

        const fetchCall = vi.mocked(fetch).mock.calls[0]!
        expect(String(fetchCall[0])).toMatch(/^https:\/\/us\.posthog\.com/)
    })

    it('rewrites redirect_uri when callback was intercepted by the proxy', async () => {
        const clientHash = await hashKey('proxy_client_456')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve('eu')
            }
            if (key === `callback:${clientHash}`) {
                return Promise.resolve('http://localhost:3000/callback')
            }
            if (key === 'client:proxy_client_456' && type === 'json') {
                return Promise.resolve({
                    us_client_id: 'us_real_id',
                    eu_client_id: 'eu_real_id',
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        vi.stubGlobal(
            'fetch',
            vi.fn().mockResolvedValue(
                new Response(JSON.stringify({ access_token: 'pha_eu_token', token_type: 'bearer' }), {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                })
            )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=authorization_code&code=test_code&client_id=proxy_client_456&redirect_uri=http%3A%2F%2Flocalhost%3A3000%2Fcallback',
        })

        const response = await handleToken(request, mockKV, {})
        expect(response.status).toBe(200)

        const fetchCall = vi.mocked(fetch).mock.calls[0]!
        expect(String(fetchCall[0])).toMatch(/^https:\/\/eu\.posthog\.com/)

        // Verify redirect_uri was rewritten to proxy callback
        const sentBody = new URLSearchParams(fetchCall[1]!.body as string)
        expect(sentBody.get('redirect_uri')).toBe('https://oauth.posthog.com/oauth/callback/eu_real_id/')
        expect(sentBody.get('client_id')).toBe('eu_real_id')
    })

    it('rewrites client_secret for confidential clients', async () => {
        const clientHash = await hashKey('proxy_client_789')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve('eu')
            }
            if (key === `callback:${clientHash}`) {
                return Promise.resolve('https://claude.ai/api/mcp/auth_callback')
            }
            if (key === 'client:proxy_client_789' && type === 'json') {
                return Promise.resolve({
                    us_client_id: 'proxy_client_789',
                    eu_client_id: 'eu_real_id',
                    us_client_secret: 'us_secret_abc',
                    eu_client_secret: 'eu_secret_xyz',
                    redirect_uris: ['https://claude.ai/api/mcp/auth_callback'],
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        vi.stubGlobal(
            'fetch',
            vi.fn().mockResolvedValue(
                new Response(JSON.stringify({ access_token: 'pha_eu_token', token_type: 'bearer' }), {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                })
            )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=authorization_code&code=test_code&client_id=proxy_client_789&client_secret=us_secret_abc&redirect_uri=https%3A%2F%2Fclaude.ai%2Fapi%2Fmcp%2Fauth_callback',
        })

        const response = await handleToken(request, mockKV, {})
        expect(response.status).toBe(200)

        const fetchCall = vi.mocked(fetch).mock.calls[0]!
        const sentBody = new URLSearchParams(fetchCall[1]!.body as string)
        expect(sentBody.get('client_id')).toBe('eu_real_id')
        expect(sentBody.get('client_secret')).toBe('eu_secret_xyz')
        expect(sentBody.get('redirect_uri')).toBe('https://oauth.posthog.com/oauth/callback/eu_real_id/')
    })

    it('returns error for authorization_code grant when region is unknown', async () => {
        mockKVGetValue(mockKV, null)

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=authorization_code&code=test_code&client_id=unknown_client',
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        expect(response.status).toBe(400)
        expect(data.error).toBe('invalid_request')
    })

    it('returns 400 for malformed JSON body', async () => {
        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{invalid json',
        })

        const response = await handleToken(request, mockKV, {})
        expect(response.status).toBe(400)
        const data = (await response.json()) as Record<string, unknown>
        expect(data.error).toBe('invalid_request')
        expect(data.error_description).toBe('Malformed JSON body')
    })

    it('rejects a token request that repeats a parameter the regional server reads differently', async () => {
        vi.stubGlobal('fetch', vi.fn())

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=authorization_code&code=test_code&client_id=victim_client&client_id=attacker_client',
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        expect(response.status).toBe(400)
        expect(data.error).toBe('invalid_request')
        expect(data.error_description).toBe('Duplicate client_id parameter is not allowed')
        expect(vi.mocked(fetch)).not.toHaveBeenCalled()
    })

    it('falls back to try-both for refresh_token grants without mapping', async () => {
        mockKVGetValue(mockKV, null)

        vi.stubGlobal(
            'fetch',
            vi
                .fn()
                .mockResolvedValueOnce(
                    new Response(JSON.stringify({ error: 'invalid_grant' }), {
                        status: 400,
                        headers: { 'Content-Type': 'application/json' },
                    })
                )
                .mockResolvedValueOnce(
                    new Response(
                        JSON.stringify({
                            access_token: 'pha_eu_refreshed',
                            token_type: 'bearer',
                        }),
                        { status: 200, headers: { 'Content-Type': 'application/json' } }
                    )
                )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=refresh_token&refresh_token=rt_test&client_id=unknown_client',
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        expect(data.access_token).toBe('pha_eu_refreshed')
        expect(vi.mocked(fetch)).toHaveBeenCalledTimes(2)
    })

    it('uses client mapping for refresh_token when region KV has expired', async () => {
        const clientHash = await hashKey('proxy_client_mapped')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            // Region KV has expired — return null
            if (key === `region:${clientHash}`) {
                return Promise.resolve(null)
            }
            // Client mapping is permanent — still available
            if (key === 'client:proxy_client_mapped' && type === 'json') {
                return Promise.resolve({
                    us_client_id: 'proxy_client_mapped',
                    eu_client_id: 'eu_real_id',
                    us_client_secret: 'us_secret',
                    eu_client_secret: 'eu_secret',
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        vi.stubGlobal(
            'fetch',
            vi
                .fn()
                // US attempt fails — refresh token was issued by EU
                .mockResolvedValueOnce(
                    new Response(JSON.stringify({ error: 'invalid_grant' }), {
                        status: 400,
                        headers: { 'Content-Type': 'application/json' },
                    })
                )
                // EU attempt succeeds with correctly rewritten client_id
                .mockResolvedValueOnce(
                    new Response(
                        JSON.stringify({
                            access_token: 'pha_eu_refreshed',
                            token_type: 'bearer',
                        }),
                        { status: 200, headers: { 'Content-Type': 'application/json' } }
                    )
                )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=refresh_token&refresh_token=rt_eu_token&client_id=proxy_client_mapped&client_secret=us_secret',
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        expect(response.status).toBe(200)
        expect(data.access_token).toBe('pha_eu_refreshed')

        // Verify US attempt used the US client_id (which is the proxy client_id)
        const usCall = vi.mocked(fetch).mock.calls[0]!
        const usBody = new URLSearchParams(usCall[1]!.body as string)
        expect(String(usCall[0])).toMatch(/^https:\/\/us\.posthog\.com/)
        expect(usBody.get('client_id')).toBe('proxy_client_mapped')
        expect(usBody.get('client_secret')).toBe('us_secret')

        // Verify EU attempt used the rewritten EU client_id and secret
        const euCall = vi.mocked(fetch).mock.calls[1]!
        const euBody = new URLSearchParams(euCall[1]!.body as string)
        expect(String(euCall[0])).toMatch(/^https:\/\/eu\.posthog\.com/)
        expect(euBody.get('client_id')).toBe('eu_real_id')
        expect(euBody.get('client_secret')).toBe('eu_secret')

        // Verify region was re-stored in KV for subsequent requests
        expect(vi.mocked(mockKV.put)).toHaveBeenCalledWith(`region:${clientHash}`, 'eu', { expirationTtl: 3600 })
    })

    it('uses client mapping and succeeds on first region (US) without trying EU', async () => {
        const clientHash = await hashKey('proxy_client_us')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve(null)
            }
            if (key === 'client:proxy_client_us' && type === 'json') {
                return Promise.resolve({
                    us_client_id: 'proxy_client_us',
                    eu_client_id: 'eu_real_id',
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        vi.stubGlobal(
            'fetch',
            vi.fn().mockResolvedValueOnce(
                new Response(JSON.stringify({ access_token: 'pha_us_refreshed', token_type: 'bearer' }), {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                })
            )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=refresh_token&refresh_token=rt_us_token&client_id=proxy_client_us',
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        expect(response.status).toBe(200)
        expect(data.access_token).toBe('pha_us_refreshed')
        // Only one fetch call — did not try EU
        expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1)

        // Verify US attempt used the correct client_id
        const usCall = vi.mocked(fetch).mock.calls[0]!
        const usBody = new URLSearchParams(usCall[1]!.body as string)
        expect(String(usCall[0])).toMatch(/^https:\/\/us\.posthog\.com/)
        expect(usBody.get('client_id')).toBe('proxy_client_us')

        // Region re-stored as US
        expect(vi.mocked(mockKV.put)).toHaveBeenCalledWith(`region:${clientHash}`, 'us', { expirationTtl: 3600 })
    })

    it.each([
        {
            scenario: 'both regions reject the grant',
            usStatus: 400,
            usBody: JSON.stringify({ error: 'invalid_grant', error_description: 'US rejected' }),
            euStatus: 400,
            euBody: JSON.stringify({ error: 'invalid_grant', error_description: 'EU rejected' }),
            expectedStatus: 400,
            expectedBody: JSON.stringify({ error: 'invalid_grant', error_description: 'US rejected' }),
        },
        {
            scenario: 'US is unhealthy and EU returns a client error',
            usStatus: 502,
            usBody: 'bad gateway',
            euStatus: 400,
            euBody: JSON.stringify({ error: 'invalid_grant', error_description: 'EU rejected' }),
            expectedStatus: 400,
            expectedBody: JSON.stringify({ error: 'invalid_grant', error_description: 'EU rejected' }),
        },
    ])(
        'forwards the regional response on the mapping path when $scenario',
        async ({ usStatus, usBody, euStatus, euBody, expectedStatus, expectedBody }) => {
            const clientHash = await hashKey('proxy_client_bad')
            mockKVGet(mockKV, (key: string, type?: unknown) => {
                if (key === `region:${clientHash}`) {
                    return Promise.resolve(null)
                }
                if (key === 'client:proxy_client_bad' && type === 'json') {
                    return Promise.resolve({
                        us_client_id: 'proxy_client_bad',
                        eu_client_id: 'eu_real_id',
                        created_at: Date.now(),
                    })
                }
                return Promise.resolve(null)
            })

            vi.stubGlobal(
                'fetch',
                vi
                    .fn()
                    .mockResolvedValueOnce(new Response(usBody, { status: usStatus }))
                    .mockResolvedValueOnce(new Response(euBody, { status: euStatus }))
            )

            const request = new Request('https://oauth.posthog.com/oauth/token/', {
                method: 'POST',
                headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                body: 'grant_type=refresh_token&refresh_token=rt_expired&client_id=proxy_client_bad',
            })

            const response = await handleToken(request, mockKV, {})

            expect(response.status).toBe(expectedStatus)
            expect(await response.text()).toBe(expectedBody)
            // Tried both regions
            expect(vi.mocked(fetch)).toHaveBeenCalledTimes(2)
            // Did not re-store region
            expect(vi.mocked(mockKV.put)).not.toHaveBeenCalled()
        }
    )

    it.each([
        {
            scenario: 'both regions reject the grant',
            usStatus: 400,
            usBody: JSON.stringify({ error: 'invalid_grant', error_description: 'Token is expired' }),
            euStatus: 400,
            euBody: JSON.stringify({ error: 'invalid_grant', error_description: 'Token is expired' }),
            expectedStatus: 400,
            expectedBody: JSON.stringify({ error: 'invalid_grant', error_description: 'Token is expired' }),
        },
        {
            scenario: 'US is unhealthy and EU returns a client error',
            usStatus: 502,
            usBody: 'bad gateway',
            euStatus: 400,
            euBody: JSON.stringify({ error: 'invalid_grant' }),
            expectedStatus: 400,
            expectedBody: JSON.stringify({ error: 'invalid_grant' }),
        },
        {
            scenario: 'both regions are unhealthy',
            usStatus: 500,
            usBody: 'upstream failure',
            euStatus: 503,
            euBody: 'service unavailable',
            expectedStatus: 500,
            expectedBody: 'upstream failure',
        },
        {
            scenario: 'US answers below 400 and EU returns a client error',
            usStatus: 302,
            usBody: '',
            euStatus: 400,
            euBody: JSON.stringify({ error: 'invalid_grant' }),
            expectedStatus: 400,
            expectedBody: JSON.stringify({ error: 'invalid_grant' }),
        },
    ])(
        'forwards the regional response when $scenario',
        async ({ usStatus, usBody, euStatus, euBody, expectedStatus, expectedBody }) => {
            mockKVGetValue(mockKV, null)

            vi.stubGlobal(
                'fetch',
                vi
                    .fn()
                    .mockResolvedValueOnce(new Response(usBody, { status: usStatus }))
                    .mockResolvedValueOnce(new Response(euBody, { status: euStatus }))
            )

            const request = new Request('https://oauth.posthog.com/oauth/token/', {
                method: 'POST',
                headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                body: 'grant_type=refresh_token&refresh_token=rt_dead&client_id=unknown_client',
            })

            const response = await handleToken(request, mockKV, {})

            expect(response.status).toBe(expectedStatus)
            expect(await response.text()).toBe(expectedBody)
            expect(vi.mocked(fetch)).toHaveBeenCalledTimes(2)
        }
    )

    it('does not use client mapping for authorization_code even when mapping exists', async () => {
        const clientHash = await hashKey('proxy_client_authcode')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve(null)
            }
            if (key === 'client:proxy_client_authcode' && type === 'json') {
                return Promise.resolve({
                    us_client_id: 'proxy_client_authcode',
                    eu_client_id: 'eu_real_id',
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=authorization_code&code=test_code&client_id=proxy_client_authcode',
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        // Should return error, not attempt mapping-based routing
        expect(response.status).toBe(400)
        expect(data.error_description).toBe('Unable to determine region for this authorization code')
        expect(vi.mocked(fetch)).not.toHaveBeenCalled()
    })

    it('uses client mapping with JSON content type', async () => {
        const clientHash = await hashKey('proxy_client_json')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve(null)
            }
            if (key === 'client:proxy_client_json' && type === 'json') {
                return Promise.resolve({
                    us_client_id: 'proxy_client_json',
                    eu_client_id: 'eu_json_id',
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        vi.stubGlobal(
            'fetch',
            vi
                .fn()
                .mockResolvedValueOnce(
                    new Response(JSON.stringify({ error: 'invalid_grant' }), {
                        status: 400,
                        headers: { 'Content-Type': 'application/json' },
                    })
                )
                .mockResolvedValueOnce(
                    new Response(JSON.stringify({ access_token: 'pha_eu_json', token_type: 'bearer' }), {
                        status: 200,
                        headers: { 'Content-Type': 'application/json' },
                    })
                )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                grant_type: 'refresh_token',
                refresh_token: 'rt_json_token',
                client_id: 'proxy_client_json',
            }),
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        expect(response.status).toBe(200)
        expect(data.access_token).toBe('pha_eu_json')

        // Verify EU attempt rewrote the client_id in JSON body
        const euCall = vi.mocked(fetch).mock.calls[1]!
        const euBody = JSON.parse(euCall[1]!.body as string) as Record<string, unknown>
        expect(euBody.client_id).toBe('eu_json_id')
    })

    it('skips EU when eu_client_id is null in the mapping', async () => {
        const clientHash = await hashKey('proxy_client_us_only')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve(null)
            }
            if (key === 'client:proxy_client_us_only' && type === 'json') {
                return Promise.resolve({
                    us_client_id: 'proxy_client_us_only',
                    eu_client_id: null,
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        vi.stubGlobal(
            'fetch',
            vi.fn().mockResolvedValueOnce(
                new Response(JSON.stringify({ access_token: 'pha_us_only', token_type: 'bearer' }), {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                })
            )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=refresh_token&refresh_token=rt_token&client_id=proxy_client_us_only',
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        expect(response.status).toBe(200)
        expect(data.access_token).toBe('pha_us_only')
        // Only US was tried — EU was skipped because eu_client_id is null
        expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1)
        const usCall = vi.mocked(fetch).mock.calls[0]!
        expect(String(usCall[0])).toMatch(/^https:\/\/us\.posthog\.com/)
        expect(vi.mocked(mockKV.put)).toHaveBeenCalledWith(`region:${clientHash}`, 'us', { expirationTtl: 3600 })
    })

    it('skips US when us_client_id is null in the mapping', async () => {
        const clientHash = await hashKey('proxy_client_eu_only')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve(null)
            }
            if (key === 'client:proxy_client_eu_only' && type === 'json') {
                return Promise.resolve({
                    us_client_id: null,
                    eu_client_id: 'eu_only_id',
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        vi.stubGlobal(
            'fetch',
            vi.fn().mockResolvedValueOnce(
                new Response(JSON.stringify({ access_token: 'pha_eu_only', token_type: 'bearer' }), {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                })
            )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=refresh_token&refresh_token=rt_token&client_id=proxy_client_eu_only',
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        expect(response.status).toBe(200)
        expect(data.access_token).toBe('pha_eu_only')
        // Only EU was tried — US was skipped because us_client_id is null
        expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1)
        const euCall = vi.mocked(fetch).mock.calls[0]!
        expect(String(euCall[0])).toMatch(/^https:\/\/eu\.posthog\.com/)
        const euBody = new URLSearchParams(euCall[1]!.body as string)
        expect(euBody.get('client_id')).toBe('eu_only_id')
        expect(vi.mocked(mockKV.put)).toHaveBeenCalledWith(`region:${clientHash}`, 'eu', { expirationTtl: 3600 })
    })

    it('does not rewrite the client_id for an ID-JAG assertion exchange', async () => {
        // Rewriting it to the regional id makes every EU exchange fail with invalid_grant.
        const clientHash = await hashKey('proxy_client_id_jag')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve('eu')
            }
            if (key === 'client:proxy_client_id_jag' && type === 'json') {
                return Promise.resolve({
                    us_client_id: 'proxy_client_id_jag',
                    eu_client_id: 'eu_real_id',
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        vi.stubGlobal(
            'fetch',
            vi.fn().mockResolvedValue(
                new Response(JSON.stringify({ access_token: 'id_jag_access_token', token_type: 'bearer' }), {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                })
            )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer&assertion=an.id.jag&client_id=proxy_client_id_jag',
        })

        const response = await handleToken(request, mockKV, {})

        expect(response.status).toBe(200)
        for (const call of vi.mocked(fetch).mock.calls) {
            const forwarded = new URLSearchParams(String((call[1] as RequestInit).body))
            expect(forwarded.get('client_id')).toBe('proxy_client_id_jag')
        }
    })

    it.each([
        ['eu', 'https://eu.posthog.com/project/123', 'oauth-wag+jwt', [/^https:\/\/eu\.posthog\.com/]],
        ['eu without a scheme', 'eu.posthog.com/project/123', 'oauth-wag+jwt', [/^https:\/\/eu\.posthog\.com/]],
        [
            'an ID-JAG naming eu',
            'https://eu.posthog.com/project/123',
            'oauth-id-jag+jwt',
            [/^https:\/\/us\.posthog\.com/, /^https:\/\/eu\.posthog\.com/],
        ],
        [
            'an oversized grant naming eu',
            `https://eu.posthog.com/project/${'1'.repeat(20000)}`,
            'oauth-wag+jwt',
            [/^https:\/\/us\.posthog\.com/, /^https:\/\/eu\.posthog\.com/],
        ],
    ])('sends a workload grant for %s to the region its aud_tenant names', async (_name, audTenant, typ, expected) => {
        mockKVGet(mockKV, () => Promise.resolve(null))
        vi.stubGlobal(
            'fetch',
            vi.fn().mockResolvedValue(new Response(JSON.stringify({ error: 'invalid_grant' }), { status: 400 }))
        )
        const encode = (value: object): string => btoa(JSON.stringify(value)).replace(/=+$/, '')
        const assertion = `${encode({ typ, alg: 'ES256' })}.${encode({ aud_tenant: audTenant })}.signature`

        await handleToken(
            new Request('https://oauth.posthog.com/oauth/token/', {
                method: 'POST',
                headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                body: `grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer&assertion=${assertion}`,
            }),
            mockKV,
            {}
        )

        expect(vi.mocked(fetch).mock.calls.map((call) => String(call[0]))).toEqual(
            expected.map((pattern) => expect.stringMatching(pattern))
        )
    })

    it('serves the upstream id_token unchanged when no signing key is configured', async () => {
        // The worker can be deployed before the secret exists.
        const clientHash = await hashKey('proxy_client_oidc')
        mockKVGet(mockKV, (key: string) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve('us')
            }
            return Promise.resolve(null)
        })

        vi.stubGlobal(
            'fetch',
            vi.fn().mockResolvedValue(
                new Response(JSON.stringify({ access_token: 'pha_test_token', id_token: 'regional.id.token' }), {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                })
            )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=authorization_code&code=test_code&client_id=proxy_client_oidc',
        })

        const response = await handleToken(request, mockKV, {})
        const data = (await response.json()) as Record<string, unknown>

        expect(response.status).toBe(200)
        expect(data.id_token).toBe('regional.id.token')
    })

    it('addresses the re-issued id_token to the proxy client_id the region knows regionally', async () => {
        // A client registered through the proxy holds an id neither region issues tokens to.
        const clientHash = await hashKey('proxy_client_mapped')
        mockKVGet(mockKV, (key: string, type?: unknown) => {
            if (key === `region:${clientHash}`) {
                return Promise.resolve('eu')
            }
            if (key === 'client:proxy_client_mapped' && type === 'json') {
                return Promise.resolve({
                    us_client_id: 'proxy_client_mapped',
                    eu_client_id: 'eu_real_id',
                    created_at: Date.now(),
                })
            }
            return Promise.resolve(null)
        })

        const regional = await generateKeyPair('RS256', { extractable: true })
        const regionalJwk = await exportJWK(regional.publicKey)
        const proxyKey = await generateKeyPair('RS256', { extractable: true })
        const issuedAt = Math.floor(Date.now() / 1000)
        const regionalIdToken = await new SignJWT({ email: 'someone@example.com' })
            .setProtectedHeader({ alg: 'RS256' })
            .setIssuer('https://eu.posthog.com')
            .setSubject('018f0000-0000-7000-8000-000000000000')
            .setAudience('eu_real_id')
            .setIssuedAt(issuedAt)
            .setExpirationTime(issuedAt + 3600)
            .sign(regional.privateKey)

        vi.stubGlobal(
            'fetch',
            vi.fn((url: string) =>
                Promise.resolve(
                    String(url).includes('/.well-known/jwks.json')
                        ? new Response(JSON.stringify({ keys: [regionalJwk] }), { status: 200 })
                        : new Response(JSON.stringify({ access_token: 'pha_token', id_token: regionalIdToken }), {
                              status: 200,
                              headers: { 'Content-Type': 'application/json' },
                          })
                )
            )
        )

        const request = new Request('https://oauth.posthog.com/oauth/token/', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: 'grant_type=authorization_code&code=test_code&client_id=proxy_client_mapped',
        })

        const response = await handleToken(request, mockKV, {
            OIDC_SIGNING_KEY: await exportPKCS8(proxyKey.privateKey),
        })
        const data = (await response.json()) as Record<string, unknown>

        expect(response.status).toBe(200)
        const claims = decodeJwt(data.id_token as string)
        expect(claims.iss).toBe('https://oauth.posthog.com')
        expect(claims.aud).toBe('proxy_client_mapped')
        expect(claims.sub).toBe('018f0000-0000-7000-8000-000000000000')
    })
})
