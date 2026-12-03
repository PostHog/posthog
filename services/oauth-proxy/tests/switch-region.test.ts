import { afterEach, describe, expect, it, vi } from 'vitest'

import { handleAuthorize } from '@/handlers/authorize'
import worker from '@/index'
import { putClientMapping } from '@/lib/kv'

import { createInMemoryKV } from './helpers'

const CLIENT_REDIRECT_URI = 'https://client.example.com/callback'

async function storeClient(kv: KVNamespace): Promise<void> {
    await putClientMapping(kv, 'client_us', {
        us_client_id: 'client_us',
        eu_client_id: 'client_eu',
        redirect_uris: [CLIENT_REDIRECT_URI],
        created_at: Date.now(),
    })
}

async function startUsFlow(kv: KVNamespace): Promise<URL> {
    const request = new Request(
        `https://oauth.posthog.com/oauth/authorize/?client_id=client_us&redirect_uri=${CLIENT_REDIRECT_URI}&response_type=code&state=client_state&code_challenge=challenge&code_challenge_method=S256&scope=openid+user%3Aread&resource=https%3A%2F%2Fmcp.example.com%2F&_region=us`
    )
    const response = await handleAuthorize(request, kv)
    return new URL(response.headers.get('location')!)
}

function switchRequest(regionalAuthorize: URL, region: string, overrides: Record<string, string> = {}): Request {
    const query = new URLSearchParams(regionalAuthorize.searchParams)
    for (const [key, value] of Object.entries(overrides)) {
        query.set(key, value)
    }
    query.set('_region', region)
    return new Request(`https://oauth.posthog.com/oauth/switch-region/?${query}`)
}

function callbackRequest(regionalAuthorize: URL, code: string): Request {
    return new Request(
        `${regionalAuthorize.searchParams.get('redirect_uri')}?code=${code}&state=${regionalAuthorize.searchParams.get('state')}`
    )
}

async function switchedFlow(overrides: Record<string, string> = {}, region: string = 'eu'): Promise<Response> {
    const kv = createInMemoryKV()
    await storeClient(kv)
    const usAuthorize = await startUsFlow(kv)
    return worker.fetch(switchRequest(usAuthorize, region, overrides), { AUTH_KV: kv })
}

describe('switch region', () => {
    afterEach(() => {
        vi.useRealTimers()
    })

    it("restarts the flow in the other region and returns that region's code to the client with its own state", async () => {
        const kv = createInMemoryKV()
        await storeClient(kv)
        const usAuthorize = await startUsFlow(kv)

        const switched = await worker.fetch(switchRequest(usAuthorize, 'eu'), { AUTH_KV: kv })

        expect(switched.status).toBe(302)
        const euAuthorize = new URL(switched.headers.get('location')!)
        expect(`${euAuthorize.origin}${euAuthorize.pathname}`).toBe('https://eu.posthog.com/oauth/authorize/')
        expect(euAuthorize.searchParams.get('client_id')).toBe('client_eu')
        expect(euAuthorize.searchParams.get('redirect_uri')).toBe('https://oauth.posthog.com/oauth/callback/client_eu/')
        expect(euAuthorize.searchParams.get('state')).not.toBe(usAuthorize.searchParams.get('state'))
        expect(Object.fromEntries(euAuthorize.searchParams)).toMatchObject({
            response_type: 'code',
            code_challenge: 'challenge',
            code_challenge_method: 'S256',
            scope: 'openid user:read',
            resource: 'https://mcp.example.com/',
        })
        expect(euAuthorize.searchParams.has('_region')).toBe(false)

        const callback = await worker.fetch(
            new Request(
                `${euAuthorize.searchParams.get('redirect_uri')}?code=eu_code&state=${euAuthorize.searchParams.get('state')}`
            ),
            { AUTH_KV: kv }
        )

        expect(callback.status).toBe(302)
        const clientCallback = new URL(callback.headers.get('location')!)
        expect(`${clientCallback.origin}${clientCallback.pathname}`).toBe(CLIENT_REDIRECT_URI)
        expect(clientCallback.searchParams.get('code')).toBe('eu_code')
        expect(clientCallback.searchParams.get('state')).toBe('client_state')
    })

    it('asks the visitor to start again when the flow has expired, without echoing the request', async () => {
        const response = await switchedFlow({ state: '<script>alert(1)</script>' })

        expect(response.status).toBe(400)
        expect(response.headers.get('location')).toBeNull()
        expect(response.headers.get('content-type')).toContain('text/html')
        expect(response.headers.get('x-frame-options')).toBe('DENY')
        expect(response.headers.get('x-content-type-options')).toBe('nosniff')
        expect(response.headers.get('referrer-policy')).toBe('no-referrer')
        const html = await response.text()
        expect(html).toContain('start the connection again')
        expect(html).not.toContain('<script>alert(1)</script>')
    })

    it.each([
        ['on another origin', 'https://attacker.example.com/oauth/callback/client_us/'],
        ['on the shared callback path', 'https://oauth.posthog.com/oauth/callback/'],
        ['outside the callback path', 'https://oauth.posthog.com/oauth/authorize/'],
        ['with a query of its own', 'https://oauth.posthog.com/oauth/callback/client_us/?next=elsewhere'],
    ])('refuses a redirect_uri %s', async (_name, redirectUri) => {
        const response = await switchedFlow({ redirect_uri: redirectUri })

        expect(response.status).toBe(400)
        expect(response.headers.get('location')).toBeNull()
        expect(await response.json()).toMatchObject({ error: 'invalid_request' })
    })

    it.each([
        ['the region the flow already uses', 'us'],
        ['a region the proxy does not serve', 'ap'],
    ])('refuses to switch to %s', async (_name, region) => {
        const response = await switchedFlow({}, region)

        expect(response.status).toBe(400)
        expect(response.headers.get('location')).toBeNull()
        expect(await response.json()).toMatchObject({ error: 'invalid_request' })
    })

    it("keeps the flow's original expiry, so switching back and forth cannot extend it", async () => {
        vi.useFakeTimers({ toFake: ['Date'] })
        vi.setSystemTime(new Date('2026-12-02T00:00:00Z'))
        const kv = createInMemoryKV()
        await storeClient(kv)
        const usAuthorize = await startUsFlow(kv)

        vi.setSystemTime(new Date('2026-12-02T00:50:00Z'))
        const switched = await worker.fetch(switchRequest(usAuthorize, 'eu'), { AUTH_KV: kv })
        const euAuthorize = new URL(switched.headers.get('location')!)

        vi.setSystemTime(new Date('2026-12-02T00:59:30Z'))
        const switchedBack = await worker.fetch(switchRequest(euAuthorize, 'us'), { AUTH_KV: kv })
        expect(switchedBack.status).toBe(400)
        expect(await switchedBack.text()).toContain('start the connection again')

        vi.setSystemTime(new Date('2026-12-02T01:00:01Z'))
        const lateCallback = await worker.fetch(callbackRequest(euAuthorize, 'eu_code'), { AUTH_KV: kv })
        expect(lateCallback.status).toBe(400)
    })

    it.each([
        ['the switched flow', 'eu'],
        ['the original flow', 'us'],
    ])('ends every nonce of the connection once %s finishes', async (_name, finishedRegion) => {
        const kv = createInMemoryKV()
        await storeClient(kv)
        const usAuthorize = await startUsFlow(kv)
        const switched = await worker.fetch(switchRequest(usAuthorize, 'eu'), { AUTH_KV: kv })
        const euAuthorize = new URL(switched.headers.get('location')!)
        const [finished, other] = finishedRegion === 'eu' ? [euAuthorize, usAuthorize] : [usAuthorize, euAuthorize]

        const firstCallback = await worker.fetch(callbackRequest(finished, 'first_code'), { AUTH_KV: kv })
        expect(firstCallback.status).toBe(302)

        const secondCallback = await worker.fetch(callbackRequest(other, 'second_code'), { AUTH_KV: kv })
        expect(secondCallback.status).toBe(400)
        const switchedAgain = await worker.fetch(switchRequest(other, finishedRegion), { AUTH_KV: kv })
        expect(switchedAgain.status).toBe(400)
        expect(switchedAgain.headers.get('location')).toBeNull()
    })
})
