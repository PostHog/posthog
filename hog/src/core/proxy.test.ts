import { describe, expect, test } from 'bun:test'

import { proxyFor, type ProxyRoute } from './proxy'

const US = new URL('https://us.posthog.com/oauth/device-authorization/')
const SELF_HOSTED = new URL('http://ph.example.com:8010/oauth/device-authorization/')
const VIA = (variable: string, origin: string | undefined, noProxyVariable = 'NO_PROXY'): ProxyRoute => ({
    variable,
    origin,
    noProxyVariable,
})

describe('proxyFor', () => {
    test.each([
        ['no proxy variable', {}, US, undefined],
        ['HTTPS_PROXY', { HTTPS_PROXY: 'http://proxy:3128' }, US, VIA('HTTPS_PROXY', 'http://proxy:3128')],
        [
            'the lowercase variable over the uppercase one',
            { https_proxy: 'http://low:1', HTTPS_PROXY: 'http://up:2' },
            US,
            VIA('https_proxy', 'http://low:1'),
        ],
        ['HTTP_PROXY alone, which Bun never uses for https', { HTTP_PROXY: 'http://proxy:3128' }, US, undefined],
        [
            'HTTP_PROXY for an http host',
            { HTTP_PROXY: 'http://proxy:3128' },
            SELF_HOSTED,
            VIA('HTTP_PROXY', 'http://proxy:3128'),
        ],
        [
            'a proxy without a scheme, as http',
            { HTTPS_PROXY: 'proxy.internal:8080' },
            US,
            VIA('HTTPS_PROXY', 'http://proxy.internal:8080'),
        ],
        [
            'a proxy with a user name and password, without them',
            { HTTPS_PROXY: 'http://agent:s3cret@proxy:3128/path' },
            US,
            VIA('HTTPS_PROXY', 'http://proxy:3128'),
        ],
        [
            'a password with an unencoded #, without an origin made of the credentials',
            { HTTPS_PROXY: 'http://admin:1234#xyz@proxy:3128' },
            US,
            VIA('HTTPS_PROXY', undefined),
        ],
        [
            'user info with an unencoded @ and #, without an origin made of the password',
            { HTTPS_PROXY: 'http://a@b:12#d@proxy:3128' },
            US,
            VIA('HTTPS_PROXY', undefined),
        ],
        ['a SOCKS proxy, without an origin', { HTTPS_PROXY: 'socks5://proxy:1080' }, US, VIA('HTTPS_PROXY', undefined)],
        ['a proxy set to empty quotes, as unset', { HTTPS_PROXY: "''" }, US, undefined],
        ['NO_PROXY naming the host', { HTTPS_PROXY: 'http://proxy:3128', NO_PROXY: 'us.posthog.com' }, US, undefined],
        [
            'no_proxy naming a parent domain',
            { HTTPS_PROXY: 'http://proxy:3128', no_proxy: '.posthog.com' },
            US,
            undefined,
        ],
        ['NO_PROXY of *', { HTTPS_PROXY: 'http://proxy:3128', NO_PROXY: '*' }, US, undefined],
        [
            'NO_PROXY naming the host and its port',
            { HTTP_PROXY: 'http://proxy:3128', NO_PROXY: 'ph.example.com:8010' },
            SELF_HOSTED,
            undefined,
        ],
        [
            'no_proxy alone, while NO_PROXY names the host',
            { HTTPS_PROXY: 'http://proxy:3128', no_proxy: 'localhost', NO_PROXY: '.posthog.com' },
            US,
            VIA('HTTPS_PROXY', 'http://proxy:3128', 'no_proxy'),
        ],
        [
            'NO_PROXY naming another host',
            { HTTPS_PROXY: 'http://proxy:3128', NO_PROXY: 'localhost, example.com' },
            US,
            VIA('HTTPS_PROXY', 'http://proxy:3128'),
        ],
    ])('%s', (_name, env, url, expected) => {
        expect(proxyFor(env, url)).toEqual(expected)
    })
})
