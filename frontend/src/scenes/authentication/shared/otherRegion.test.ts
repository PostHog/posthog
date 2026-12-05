import { oauthProxySwitchRegionUrl, otherRegionLoginUrl, otherRegionOf } from 'scenes/authentication/shared/otherRegion'

import { Region } from '~/types'

const PROXY_AUTHORIZE_QUERY = new URLSearchParams({
    client_id: 'client_us',
    redirect_uri: 'https://oauth.posthog.com/oauth/callback/client_us/',
    state: 'proxy_nonce',
    scope: 'openid user:read',
})

function authorizeNext(redirectUri: string, extra: Record<string, string> = {}): string {
    const query = new URLSearchParams(PROXY_AUTHORIZE_QUERY)
    query.set('redirect_uri', redirectUri)
    for (const [key, value] of Object.entries(extra)) {
        query.set(key, value)
    }
    return `/oauth/authorize/?${query}`
}

describe('otherRegion', () => {
    test.each([
        ['US points to EU', Region.US, Region.EU],
        ['EU points to US', Region.EU, Region.US],
    ])('otherRegionOf: %s', (_name, region, expected) => {
        expect(otherRegionOf(region)).toEqual(expected)
    })

    test.each([
        ['US with no query lands on eu login', Region.US, '', 'https://eu.posthog.com/login'],
        ['EU with no query lands on us login', Region.EU, '', 'https://us.posthog.com/login'],
        ['preserves the next query param', Region.US, '?next=/home', 'https://eu.posthog.com/login?next=/home'],
    ])('otherRegionLoginUrl: %s', (_name, region, search, expected) => {
        expect(otherRegionLoginUrl(region, search)).toEqual(expected)
    })

    test.each<[string, string, string | null]>([
        [
            'a flow through the proxy moves with its whole query',
            `/oauth/authorize/?${PROXY_AUTHORIZE_QUERY}`,
            `https://oauth.posthog.com/oauth/switch-region/?${PROXY_AUTHORIZE_QUERY}&_region=eu`,
        ],
        [
            'a region already in the query is replaced, not repeated',
            authorizeNext('https://oauth.posthog.com/oauth/callback/client_us/', { _region: 'us' }),
            `https://oauth.posthog.com/oauth/switch-region/?${PROXY_AUTHORIZE_QUERY}&_region=eu`,
        ],
        [
            'a flow that returns to the client directly stays',
            authorizeNext('https://client.example.com/callback'),
            null,
        ],
        [
            'a callback on a host that only starts like the proxy stays',
            authorizeNext('https://oauth.posthog.com.example.com/oauth/callback/client_us/'),
            null,
        ],
        ['a next on another origin stays', `https://example.com/oauth/authorize/?${PROXY_AUTHORIZE_QUERY}`, null],
    ])('oauthProxySwitchRegionUrl: %s', (_name, next, expected) => {
        expect(oauthProxySwitchRegionUrl(next, Region.EU)).toEqual(expected)
    })
})
