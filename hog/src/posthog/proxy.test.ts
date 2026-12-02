import { describe, expect, test } from 'bun:test'

import { proxyFor } from './proxy'

const US = new URL('https://us.posthog.com/oauth/device-authorization/')

describe('proxyFor', () => {
    test.each([
        ['no proxy variable', {}, undefined],
        ['HTTPS_PROXY', { HTTPS_PROXY: 'http://proxy:3128' }, { variable: 'HTTPS_PROXY', origin: 'http://proxy:3128' }],
        [
            'the lowercase variable over the uppercase one',
            { https_proxy: 'http://low:1', HTTPS_PROXY: 'http://up:2' },
            { variable: 'https_proxy', origin: 'http://low:1' },
        ],
        ['HTTP_PROXY alone, which Bun never uses for https', { HTTP_PROXY: 'http://proxy:3128' }, undefined],
        [
            'a proxy without a scheme, as http',
            { HTTPS_PROXY: 'proxy.internal:8080' },
            { variable: 'HTTPS_PROXY', origin: 'http://proxy.internal:8080' },
        ],
        [
            'a proxy with a user name and password, without them',
            { HTTPS_PROXY: 'http://agent:s3cret@proxy:3128/path' },
            { variable: 'HTTPS_PROXY', origin: 'http://proxy:3128' },
        ],
        ['NO_PROXY naming the host', { HTTPS_PROXY: 'http://proxy:3128', NO_PROXY: 'us.posthog.com' }, undefined],
        ['NO_PROXY naming a parent domain', { HTTPS_PROXY: 'http://proxy:3128', no_proxy: '.posthog.com' }, undefined],
        ['NO_PROXY of *', { HTTPS_PROXY: 'http://proxy:3128', NO_PROXY: '*' }, undefined],
        [
            'NO_PROXY naming another host',
            { HTTPS_PROXY: 'http://proxy:3128', NO_PROXY: 'localhost, example.com' },
            { variable: 'HTTPS_PROXY', origin: 'http://proxy:3128' },
        ],
    ])('%s', (_name, env, expected) => {
        expect(proxyFor(env, US)).toEqual(expected)
    })
})
