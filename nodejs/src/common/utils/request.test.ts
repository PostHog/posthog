import dns from 'dns/promises'
import { range } from 'lodash'
import http from 'node:http'
import net, { AddressInfo } from 'node:net'
import { register } from 'prom-client'

import { getDefaultCommonConfig, getExternalRequestConfig } from '~/common/config'
import { deleteKeysWithPrefix } from '~/common/redis/_tests/redis'
import { createRedisV2PoolFromConfig } from '~/common/redis/redis-v2'

import { parseJSON } from './json-parse'
import { logger } from './logger'
import {
    FetchOptions,
    ResponseTooLargeError,
    SecureRequestError,
    fetch,
    httpStaticLookup,
    internalFetch,
    legacyFetch,
    raiseIfUserProvidedUrlUnsafe,
} from './request'

const realDnsLookup = jest.requireActual('dns/promises').lookup
jest.mock('dns/promises', () => ({
    lookup: jest.fn((hostname: string, options?: any) => {
        return realDnsLookup(hostname, options)
    }),
}))

// Local HTTP server used in place of flaky external services (httpbin.org, example.com).
// Serves a few httpbin-compatible routes plus a default 200 response.
let testServer: http.Server
let baseUrl: string

beforeAll(async () => {
    testServer = http.createServer((req, res) => {
        const url = new URL(req.url ?? '/', `http://${req.headers.host}`)
        if (url.pathname === '/get') {
            res.writeHead(200, { 'content-type': 'application/json' })
            res.end(JSON.stringify({ url: url.toString() }))
        } else if (url.pathname === '/status/404') {
            res.writeHead(404)
            res.end()
        } else if (url.pathname === '/bom') {
            res.writeHead(200, { 'content-type': 'application/json' })
            res.end('\ufeff{"ok":true}')
        } else if (url.pathname === '/stream/50') {
            res.writeHead(200, { 'content-type': 'application/json' })
            for (let i = 0; i < 50; i++) {
                res.write(JSON.stringify({ id: i }) + '\n')
            }
            res.end()
        } else {
            res.writeHead(200, { 'content-type': 'text/html' })
            res.end('<html><body>Example</body></html>')
        }
    })
    await new Promise<void>((resolve) => testServer.listen(0, '127.0.0.1', resolve))
    baseUrl = `http://127.0.0.1:${(testServer.address() as AddressInfo).port}`
})

afterAll(async () => {
    // undici keeps connections alive, so force them closed or server.close() never resolves.
    testServer.closeAllConnections()
    await new Promise<void>((resolve, reject) => testServer.close((err) => (err ? reject(err) : resolve())))
})

async function withIsolatedRequestModule(
    overrides: Record<string, string>,
    run: (fresh: typeof import('./request')) => Promise<void>
): Promise<void> {
    const env = { NODE_ENV: 'test', ...overrides }
    const originalValues = Object.fromEntries(Object.keys(env).map((name) => [name, process.env[name]]))
    Object.assign(process.env, env)
    try {
        await jest.isolateModulesAsync(async () => {
            // request.ts reads its config once, at module load.
            const fresh: typeof import('./request') = require('./request')
            try {
                await run(fresh)
            } finally {
                await fresh.closeSharedAgents(100)
            }
        })
    } finally {
        for (const [name, value] of Object.entries(originalValues)) {
            if (value === undefined) {
                delete process.env[name]
            } else {
                process.env[name] = value
            }
        }
    }
}

async function withIsolatedProxy(
    proxy: net.Server,
    run: (fresh: typeof import('./request')) => Promise<void>,
    overrides: Record<string, string> = {}
): Promise<void> {
    const proxySockets = new Set<net.Socket>()
    proxy.on('connection', (socket: net.Socket) => proxySockets.add(socket))
    await new Promise<void>((resolve) => proxy.listen(0, '127.0.0.1', resolve))
    try {
        await withIsolatedRequestModule(
            {
                HTTPS_PROXY: `http://127.0.0.1:${(proxy.address() as AddressInfo).port}`,
                EXTERNAL_REQUEST_CONNECT_TIMEOUT_MS: '200',
                ...overrides,
            },
            run
        )
    } finally {
        proxySockets.forEach((socket) => socket.destroy())
        proxy.close()
    }
}

function createTunnelingProxy(): http.Server {
    return http.createServer().on('connect', (request: http.IncomingMessage, socket: net.Socket, head: Buffer) => {
        const target = new URL(`http://${request.url}`)
        const upstream = net.connect(Number(target.port), target.hostname, () => {
            socket.write('HTTP/1.1 200 Connection Established\r\n\r\n')
            upstream.write(head)
            upstream.pipe(socket)
            socket.pipe(upstream)
        })
        upstream.on('error', () => socket.destroy())
        socket.on('error', () => upstream.destroy())
    })
}

function lookupThroughGuard(hostname: string): Promise<unknown> {
    return new Promise((resolve, reject) =>
        httpStaticLookup(hostname, {}, (error, addresses) => (error ? reject(error) : resolve(addresses)))
    )
}

describe('fetch', () => {
    beforeEach(() => {
        jest.setTimeout(1000)
        jest.mocked(dns.lookup).mockImplementation(realDnsLookup)
        // NOTE: We are testing production-only features hence the override
        process.env.NODE_ENV = 'production'
        delete process.env.DEBUG
    })
    describe('raiseIfUserProvidedUrlUnsafe', () => {
        it.each([
            'https://google.com?q=20', // Safe
            'https://posthog.com', // Safe
            'https://posthog.com/foo/bar', // Safe, with path
            'https://posthog.com:443', // Safe, good port
            'https://1.1.1.1', // Safe, public IP
        ])('should allow safe URLs: %s', async (url) => {
            await expect(raiseIfUserProvidedUrlUnsafe(url)).resolves.not.toThrow()
        })

        it.each([
            ['', 'Invalid URL'],
            ['@@@', 'Invalid URL'],
            ['posthog.com', 'Invalid URL'],
            ['ftp://posthog.com', 'Scheme must be either HTTP or HTTPS'],
            ['http://localhost', 'Hostname is not allowed'],
            ['http://192.168.0.5', 'Hostname is not allowed'],
            ['http://0.0.0.0', 'Hostname is not allowed'],
            ['http://10.0.0.24', 'Hostname is not allowed'],
            ['http://172.20.0.21', 'Hostname is not allowed'],
            ['http://fgtggggzzggggfd.com', 'Invalid hostname'],
            // IPv6 literal SSRF bypasses
            ['http://[::ffff:169.254.169.254]/', 'Hostname is not allowed'],
            ['http://[::ffff:127.0.0.1]/', 'Hostname is not allowed'],
            ['http://[::ffff:10.0.0.1]/', 'Hostname is not allowed'],
            ['http://[::ffff:192.168.1.1]/', 'Hostname is not allowed'],
            ['http://[::1]/', 'Hostname is not allowed'],
            ['http://[fe80::1]/', 'Hostname is not allowed'],
            ['http://[fc00::1]/', 'Hostname is not allowed'],
            ['http://[fd12:3456:789a::1]/', 'Hostname is not allowed'],
            ['http://[fe80::1%25eth0]/', 'Invalid URL'],
            ['http://[::7f00:1]/', 'Hostname is not allowed'],
            ['http://[::a9fe:a9fe]/', 'Hostname is not allowed'],
            ['http://[::127.0.0.1]/', 'Hostname is not allowed'],
            ['http://[0:0:0:0:0:0:A9FE:A9FE]/', 'Hostname is not allowed'],
            ['http://[::ffff:0:a9fe:a9fe]/', 'Hostname is not allowed'],
            ['http://[64:ff9b::a9fe:a9fe]/', 'Hostname is not allowed'],
            ['http://[64:ff9b:1::7f00:1]/', 'Hostname is not allowed'],
            ['http://[64:FF9B:1:0:0:0:A9FE:A9FE]/', 'Hostname is not allowed'],
            ['http://[2002:a9fe:a9fe::1]/', 'Hostname is not allowed'],
            ['http://[2001:0:4136:e378:8000:63bf:3fff:fdd2]/', 'Hostname is not allowed'],
            ['http://[2001:2::1]/', 'Hostname is not allowed'],
            ['http://[2001:20::1]/', 'Hostname is not allowed'],
            ['http://[2001:db8::1]/', 'Hostname is not allowed'],
            ['http://[3fff::1]/', 'Hostname is not allowed'],
            ['http://[100::1]/', 'Hostname is not allowed'],
            ['http://[5f00::1]/', 'Hostname is not allowed'],
            ['http://[fec0::1]/', 'Hostname is not allowed'],
            ['http://[ff02::1]/', 'Hostname is not allowed'],
            ['http://[::]/', 'Hostname is not allowed'],
            ['http://[4000::1]/', 'Hostname is not allowed'],
            ['http://[4000::]/', 'Hostname is not allowed'],
            ['http://[1fff:ffff:ffff:ffff:ffff:ffff:ffff:ffff]/', 'Hostname is not allowed'],
            ['http://[3fff:0fff:ffff:ffff:ffff:ffff:ffff:ffff]/', 'Hostname is not allowed'],
            ['http://198.18.0.1/', 'Hostname is not allowed'],
            ['http://198.19.255.255/', 'Hostname is not allowed'],
            ['http://192.0.0.9/', 'Hostname is not allowed'],
            ['http://100.64.0.1/', 'Hostname is not allowed'],
            ['http://0.1.2.3/', 'Hostname is not allowed'],
            ['http://240.0.0.1/', 'Hostname is not allowed'],
            ['http://255.255.255.255/', 'Hostname is not allowed'],
            ['http://192.0.2.1/', 'Hostname is not allowed'],
            ['http://2130706433/', 'Hostname is not allowed'],
            ['http://0x7f000001/', 'Hostname is not allowed'],
            ['http://0177.0.0.1/', 'Hostname is not allowed'],
            ['http://127.1/', 'Hostname is not allowed'],
            ['http://[::ffff:198.18.0.1]/', 'Hostname is not allowed'],
        ])('should raise against unsafe URLs: %s', async (url, error) => {
            await expect(raiseIfUserProvidedUrlUnsafe(url)).rejects.toThrow(error)
        })
    })

    describe('out-of-band domain detection', () => {
        const originalCloudDeployment = process.env.CLOUD_DEPLOYMENT
        let info: jest.SpyInstance

        beforeEach(() => {
            process.env.CLOUD_DEPLOYMENT = 'US'
            info = jest.spyOn(logger, 'info').mockImplementation(() => undefined)
            // A real lookup of a listed name is the interaction this detection reports, so answer
            // it here instead of letting the suite query the collaborator.
            jest.mocked(dns.lookup).mockResolvedValue([{ address: '93.184.216.34', family: 4 }] as any)
        })

        afterEach(() => {
            info.mockRestore()
            if (originalCloudDeployment === undefined) {
                delete process.env.CLOUD_DEPLOYMENT
            } else {
                process.env.CLOUD_DEPLOYMENT = originalCloudDeployment
            }
        })

        // Both modes run the check, because it sits above the `allowUnsafe` early return. Every
        // caller passes `!isProdEnv()`, so a check below that return never runs in a test.
        it.each(['production', 'test'])('refuses a listed host in NODE_ENV=%s', async (nodeEnv) => {
            const originalNodeEnv = process.env.NODE_ENV
            process.env.NODE_ENV = nodeEnv
            try {
                // A host per case: checkOobDomain logs one line per host, team and guard per
                // window, so a shared host would suppress the second case.
                await expect(raiseIfUserProvidedUrlUnsafe(`https://${nodeEnv}.abc.oast.me/path`)).rejects.toThrow(
                    'Hostname is not allowed'
                )
            } finally {
                process.env.NODE_ENV = originalNodeEnv
            }

            expect(info).toHaveBeenCalledWith(
                'security.oob_domain_seen',
                expect.objectContaining({
                    host: `${nodeEnv}.abc.oast.me`,
                    domain: 'oast.me',
                    guard: 'node_request',
                })
            )
        })
    })

    describe('fetch call', () => {
        // By default security features are only enabled in production but for tests we want to enable them

        it('should raise if the URL is unsafe', async () => {
            await expect(fetch('http://localhost')).rejects.toMatchInlineSnapshot(
                `[SecureRequestError: Hostname is not allowed]`
            )
        })

        it('should raise if the URL is unknown', async () => {
            // nosemgrep: typescript.react.security.react-insecure-request.react-insecure-request
            await expect(fetch('http://unknown.domain.unknown')).rejects.toMatchInlineSnapshot(
                `[ResolutionError: Invalid hostname]`
            )
        })

        it('should successfully fetch from safe URLs', async () => {
            // Non-prod so the secure path allows the loopback test server (prod blocks private IPs).
            const originalNodeEnv = process.env.NODE_ENV
            process.env.NODE_ENV = 'test'
            try {
                const response = await fetch(baseUrl)
                expect(response.status).toBe(200)
            } finally {
                process.env.NODE_ENV = originalNodeEnv
            }
        })

        // The split is only worth anything if `fetch` reads the third-party setting and
        // `internalFetch` does not. Wiring either one to the other's budget fails silently: raising
        // the third-party timeout would then do nothing, or internal calls would quietly inherit it.
        it('resolves each entry point against its own timeout setting', async () => {
            const originalNodeEnv = process.env.NODE_ENV
            process.env.NODE_ENV = 'test'
            process.env.EXTERNAL_REQUEST_THIRD_PARTY_TIMEOUT_MS = '7654'
            try {
                await jest.isolateModulesAsync(async () => {
                    // Re-import against the isolated registry: request.ts reads the config once, at
                    // module load, so the override only lands on a fresh copy.
                    const fresh = require('./request')
                    const thirdPartyOptions: FetchOptions = {}
                    const internalOptions: FetchOptions = {}

                    await fresh.fetch(baseUrl, thirdPartyOptions)
                    await fresh.internalFetch(baseUrl, internalOptions)

                    expect(thirdPartyOptions.timeoutMs).toBe(7654)
                    expect(internalOptions.timeoutMs).toBe(getExternalRequestConfig().EXTERNAL_REQUEST_TIMEOUT_MS)
                })
            } finally {
                delete process.env.EXTERNAL_REQUEST_THIRD_PARTY_TIMEOUT_MS
                process.env.NODE_ENV = originalNodeEnv
            }
        }, 10000)

        it.each([
            ['the HTTP/1.1 dispatcher', false],
            ['the HTTP/2 dispatcher', true],
        ])(
            'fails a request through %s at the connect timeout when the proxy never answers the CONNECT',
            async (_dispatcher, allowH2) => {
                await withIsolatedProxy(
                    net.createServer((socket) => socket.on('data', () => undefined)),
                    async (fresh) => {
                        let guard: NodeJS.Timeout | undefined
                        const outcome = await Promise.race([
                            fresh
                                .fetchStreamed('https://images.example.com/a.png', { timeoutMs: 30_000, allowH2 })
                                .then(
                                    () => 'resolved',
                                    (error: { code?: string }) => error.code
                                ),
                            new Promise((resolve) => {
                                guard = setTimeout(() => resolve('still pending'), 3000)
                            }),
                        ])
                        clearTimeout(guard)

                        expect(outcome).toBe('UND_ERR_HEADERS_TIMEOUT')
                    }
                )
            },
            10000
        )

        it.each([
            ['the HTTP/1.1 dispatcher', false],
            ['the HTTP/2 dispatcher', true],
        ])(
            'keeps the request timeout through %s for a response that comes after the connect timeout',
            async (_dispatcher, allowH2) => {
                const slowOrigin = http.createServer((_request, response) => {
                    setTimeout(() => {
                        response.writeHead(200, { 'content-type': 'image/png' })
                        response.end('image')
                    }, 1500)
                })
                await new Promise<void>((resolve) => slowOrigin.listen(0, '127.0.0.1', resolve))
                const originPort = (slowOrigin.address() as AddressInfo).port
                try {
                    await withIsolatedProxy(createTunnelingProxy(), async (fresh) => {
                        const response = await fresh.fetchStreamed(`http://127.0.0.1:${originPort}/a.png`, {
                            timeoutMs: 5000,
                            allowH2,
                        })
                        const { bytes } = await response.read(1024)

                        expect(response.status).toBe(200)
                        expect(bytes.toString()).toBe('image')
                    })
                } finally {
                    slowOrigin.closeAllConnections()
                    slowOrigin.close()
                }
            },
            10000
        )

        it('keeps a timeout the caller set explicitly', async () => {
            const originalNodeEnv = process.env.NODE_ENV
            process.env.NODE_ENV = 'test'
            try {
                const options: FetchOptions = { timeoutMs: 1234 }
                await fetch(baseUrl, options)
                expect(options.timeoutMs).toBe(1234)
            } finally {
                process.env.NODE_ENV = originalNodeEnv
            }
        })

        it.each([
            ['http://[::ffff:169.254.169.254]/latest/api/token', 'IPv6-mapped IMDS'],
            ['http://[::ffff:127.0.0.1]/', 'IPv6-mapped loopback'],
            ['http://[::ffff:10.0.0.1]/', 'IPv6-mapped private'],
            ['http://[::ffff:192.168.1.1]/', 'IPv6-mapped private'],
            ['http://[::1]/', 'IPv6 loopback'],
            ['http://[fe80::1]/', 'IPv6 link-local'],
            ['http://[fc00::1]/', 'IPv6 unique-local'],
            ['http://[fd12:3456:789a::1]/', 'IPv6 unique-local'],
            ['http://[::a9fe:a9fe]/latest/api/token', 'IPv4-compatible IMDS'],
            ['http://[64:ff9b:1::7f00:1]/', 'local-use NAT64 loopback'],
            ['http://169.254.169.254/latest/api/token', 'IPv4 IMDS'],
            ['http://127.0.0.1/', 'IPv4 loopback'],
        ])('should block IP literal SSRF bypasses: %s (%s)', async (url) => {
            await expect(fetch(url)).rejects.toThrow(new SecureRequestError('Hostname is not allowed'))
        })
    })

    describe('Address validation', () => {
        beforeEach(() => {
            jest.mocked(dns.lookup).mockClear()
        })

        it.each([
            ['0.0.0.0', 'This network'],
            ['0.1.2.3', 'This network'],
            ['127.0.0.1', 'Loopback'],
            ['127.1.2.3', 'Loopback'],
            ['169.254.0.1', 'Link-local'],
            ['169.254.1.2', 'Link-local'],
            ['255.255.255.255', 'Broadcast'],
            ['224.0.0.1', 'Non-unicast (multicast)'],
            ['192.168.1.1', 'Private network'],
            ['10.0.0.1', 'Private network'],
            ['172.16.0.1', 'Private network'],
            ['100.64.0.1', 'Shared address space'],
            ['192.0.0.9', 'IETF protocol assignments'],
            ['198.18.0.1', 'Benchmarking'],
            ['240.0.0.1', 'Reserved'],
        ])('should block requests to %s (%s)', async (ip) => {
            jest.mocked(dns.lookup).mockResolvedValue([{ address: ip, family: 4 }] as any)

            // nosemgrep: typescript.react.security.react-insecure-request.react-insecure-request
            await expect(fetch(`http://example.com`)).rejects.toThrow(new SecureRequestError(`Hostname is not allowed`))
        })

        it('uses secure DNS lookup when HTTP/2 is enabled', async () => {
            jest.mocked(dns.lookup).mockResolvedValue([{ address: '10.0.0.1', family: 4 }] as any)

            await expect(fetch('https://example.com', { allowH2: true })).rejects.toThrow(
                new SecureRequestError('Hostname is not allowed')
            )
        })

        it.each([
            ['::ffff:169.254.169.254', 'IPv6-mapped IMDS'],
            ['::ffff:127.0.0.1', 'IPv6-mapped loopback'],
            ['::ffff:10.0.0.1', 'IPv6-mapped private'],
            ['::ffff:192.168.1.1', 'IPv6-mapped private'],
            ['::ffff:0.0.0.0', 'IPv6-mapped this network'],
        ])('should block IPv6-mapped IPv4 addresses: %s (%s)', async (ip) => {
            jest.mocked(dns.lookup).mockResolvedValue([{ address: ip, family: 6 }] as any)

            // nosemgrep: typescript.react.security.react-insecure-request.react-insecure-request
            await expect(fetch(`http://example.com`)).rejects.toThrow(new SecureRequestError(`Hostname is not allowed`))
        })

        it.each([
            ['::1', 'IPv6 loopback'],
            ['fe80::1', 'IPv6 link-local'],
            ['fc00::1', 'IPv6 unique-local'],
            ['fd12:3456:789a::1', 'IPv6 unique-local'],
            ['fe80::1%eth0', 'IPv6 link-local with a zone id'],
            ['FE80:0:0:0:0:0:0:1', 'IPv6 link-local, expanded'],
            ['::a9fe:a9fe', 'IPv4-compatible IMDS'],
            ['64:ff9b::a9fe:a9fe', 'NAT64 IMDS'],
            ['64:ff9b:1::7f00:1', 'local-use NAT64 loopback'],
            ['2002:a9fe:a9fe::1', '6to4 IMDS'],
            ['2001:0:4136:e378:8000:63bf:3fff:fdd2', 'Teredo'],
            ['fec0::1', 'site-local'],
            ['3fff::1', 'documentation'],
            ['5f00::1', 'SRv6 SID'],
            ['::169.254.169.254', 'IPv4-compatible IMDS, dotted'],
            ['::1.1.1.1', 'IPv4-compatible public IPv4, dotted'],
            ['fe80::1%eth-0', 'zone id that ipaddr.js cannot parse'],
            ['2607:f8b0:4004:800::200e%lo', 'global address with a zone id'],
            ['1fff:ffff:ffff:ffff:ffff:ffff:ffff:ffff', 'last address below 2000::/3'],
            ['3fff:0fff:ffff:ffff:ffff:ffff:ffff:ffff', 'last address of 3fff::/20'],
            ['4000::', 'first address above 2000::/3'],
        ])('should block non-global pure IPv6 addresses: %s (%s)', async (ip) => {
            jest.mocked(dns.lookup).mockResolvedValue([{ address: ip, family: 6 }] as any)

            // nosemgrep: typescript.react.security.react-insecure-request.react-insecure-request
            await expect(fetch(`http://example.com`)).rejects.toThrow(new SecureRequestError(`Hostname is not allowed`))
        })

        // fetch would dial the address, so these call the lookup that undici uses and check the address it returns.
        it.each([
            '2607:f8b0:4004:800::200e',
            '2a00:1450:4001:82a::200e',
            '2001:4860:4860::8888',
            '2000::1',
            '3fff:1000::1',
            '::ffff:1.1.1.1',
            '::ffff:101:101',
        ])('should allow the global address %s', async (address) => {
            jest.mocked(dns.lookup).mockResolvedValue([{ address, family: 6 }] as any)

            await expect(lookupThroughGuard('example.com')).resolves.toEqual([{ address, family: 6 }])
        })

        it('should refuse a hostname when any of its addresses is not global', async () => {
            jest.mocked(dns.lookup).mockResolvedValue([
                { address: '2607:f8b0:4004:800::200e', family: 6 },
                { address: '::a9fe:a9fe', family: 6 },
            ] as any)

            // nosemgrep: typescript.react.security.react-insecure-request.react-insecure-request
            await expect(fetch(`http://example.com`)).rejects.toThrow(new SecureRequestError(`Hostname is not allowed`))
        })

        // A gauge that is incremented but not decremented drifts up forever, and nothing else reads this one, so a
        // leak on either path would go unnoticed until it had already made the metric useless.
        it.each([
            [
                'a lookup that resolves',
                () => jest.mocked(dns.lookup).mockResolvedValue([{ address: '10.0.0.1', family: 4 }] as any),
            ],
            ['a lookup that rejects', () => jest.mocked(dns.lookup).mockRejectedValue(new Error('ENOTFOUND'))],
        ])('releases the in-flight DNS gauge after %s', async (_name, applyMock) => {
            const readGauge = async (): Promise<number> =>
                (await register.getSingleMetric('node_dns_lookups_in_flight')!.get()).values[0].value

            applyMock()
            const before = await readGauge()

            // nosemgrep: typescript.react.security.react-insecure-request.react-insecure-request
            await expect(fetch(`http://example.com`)).rejects.toThrow()

            expect(dns.lookup).toHaveBeenCalled()
            expect(await readGauge()).toEqual(before)
        })
    })

    describe('parallel requests execution', () => {
        jest.retryTimes(3, { logErrorsBeforeRetry: true })
        // NOTE: This is inherently flakey so we disable it except when validating changes for it
        it.skip('should execute requests in parallel - completion time test', async () => {
            const delayMs = 200
            const parallelRequests = 20

            // Measure sequential execution
            const sequentialStart = performance.now()
            for (let i = 0; i < parallelRequests; i++) {
                await fetch(`https://httpbin.org/delay/${delayMs / 1000}`)
            }
            const sequentialTime = performance.now() - sequentialStart

            const parallelStart = performance.now()
            await Promise.all(range(parallelRequests).map(() => fetch(`https://httpbin.org/delay/${delayMs / 1000}`)))
            const parallelTime = performance.now() - parallelStart

            // Parallel should be significantly faster than sequential
            const speedup = sequentialTime / parallelTime
            expect(speedup).toBeGreaterThan(3)
        })
    })

    describe('new connection limit per IP address', () => {
        const ipv4 = { address: '127.0.0.1', family: 4 }
        // Nothing listens on ::1 or 127.0.0.2, so a request reaches the origin only through the fallback to 127.0.0.1.
        const ipv6First = [{ address: '::1', family: 6 }, ipv4]
        const deadIpv4First = [{ address: '127.0.0.2', family: 4 }, ipv4]
        const ipv4Mapped = [{ address: '::ffff:127.0.0.1', family: 6 }]
        const connectionLimitRedis = createRedisV2PoolFromConfig({
            connection: { url: getDefaultCommonConfig().REDIS_URL },
            poolMinSize: 1,
            poolMaxSize: 2,
        })

        beforeEach(async () => {
            for (const key of ['127.0.0.1', '127.0.0.2', '1:127.0.0.1', '1:127.0.0.2', '2:127.0.0.1']) {
                await deleteKeysWithPrefix(connectionLimitRedis, `@posthog/new-connections/${key}`)
            }
        })

        test.each<{
            name: string
            enforced: string
            addresses: { address: string; family: number }[]
            expected: (number | string)[]
            expectedConnections?: number
            teams?: number[]
            proxied?: boolean
            keepAlive?: boolean
            lookupHangs?: boolean
            lookups?: { address: string; family: number }[][]
            exemptTeams?: string
        }>([
            {
                name: 'rejects over the limit',
                enforced: 'true',
                addresses: [ipv4],
                expected: [200, 200, 'ConnectionRateLimitError'],
                expectedConnections: 2,
            },
            {
                name: 'only counts when not enforced',
                enforced: 'false',
                addresses: [ipv4],
                expected: [200, 200, 200],
                expectedConnections: 3,
            },
            {
                name: 'keeps IPv6 unlimited and the IPv4 fallback',
                enforced: 'true',
                addresses: ipv6First,
                expected: [200, 200, 'ECONNREFUSED'],
                expectedConnections: 2,
            },
            {
                name: 'charges each IPv4 fallback it keeps once',
                enforced: 'true',
                addresses: [...deadIpv4First, ipv4],
                expected: [200, 200, 'ConnectionRateLimitError'],
                expectedConnections: 2,
            },
            {
                name: 'keeps every IPv4 fallback when not enforced',
                enforced: 'false',
                addresses: deadIpv4First,
                expected: [200, 200, 200],
                expectedConnections: 3,
            },
            {
                name: 'limits an IPv4-mapped IPv6 address as IPv4',
                enforced: 'true',
                addresses: ipv4Mapped,
                expected: [200, 200, 'ConnectionRateLimitError'],
                expectedConnections: 2,
            },
            {
                name: 'limits an IPv4 address in the URL',
                enforced: 'true',
                addresses: [],
                expected: [200, 200, 'ConnectionRateLimitError'],
                expectedConnections: 2,
            },
            {
                name: 'gives each team its own budget',
                enforced: 'true',
                addresses: [ipv4],
                teams: [1, 1, 1, 2],
                expected: [200, 200, 'ConnectionRateLimitError', 200],
                expectedConnections: 3,
            },
            {
                name: 'lets an exempt team through',
                enforced: 'true',
                addresses: [ipv4],
                teams: [2, 2, 2],
                exemptTeams: '2',
                expected: [200, 200, 200],
                expectedConnections: 3,
            },
            {
                name: 'limits each new tunnel through the proxy',
                enforced: 'true',
                addresses: [ipv4],
                proxied: true,
                expected: [200, 200, 'ConnectionRateLimitError'],
                expectedConnections: 2,
            },
            {
                name: 'takes no token for a kept-alive tunnel',
                enforced: 'true',
                addresses: [ipv4],
                proxied: true,
                keepAlive: true,
                teams: [1, 1, 1, 1],
                expected: [200, 200, 200, 200],
            },
            {
                name: 'lets a tunnel through at the connect timeout when counting only and the lookup stalls',
                enforced: 'false',
                addresses: [ipv4],
                proxied: true,
                lookupHangs: true,
                teams: [1],
                expected: [200],
                expectedConnections: 1,
            },
            {
                name: 'fails a tunnel at the connect timeout when enforced and the lookup stalls',
                enforced: 'true',
                addresses: [ipv4],
                proxied: true,
                lookupHangs: true,
                teams: [1],
                expected: ['UND_ERR_CONNECT_TIMEOUT'],
                expectedConnections: 0,
            },
            {
                name: 'fails an enforced tunnel when any address it may dial is over the limit',
                enforced: 'true',
                addresses: [ipv4],
                lookups: [[deadIpv4First[0]], [deadIpv4First[0]], deadIpv4First, [ipv4], [ipv4]],
                teams: [1, 1, 1, 1, 1],
                proxied: true,
                expected: [200, 200, 'ConnectionRateLimitError', 200, 200],
                expectedConnections: 4,
            },
        ])(
            '$name, counting new connections to the origin',
            async ({
                enforced,
                addresses,
                expected,
                expectedConnections,
                teams,
                proxied,
                keepAlive,
                lookupHangs,
                lookups,
                exemptTeams,
            }) => {
                let connections = 0
                const closing = http.createServer((_req, res) => {
                    if (!keepAlive) {
                        res.setHeader('connection', 'close')
                    }
                    res.end('ok')
                })
                closing.on('connection', () => connections++)
                await new Promise<void>((resolve) => closing.listen(0, '127.0.0.1', resolve))
                const host = addresses.length === 0 ? '127.0.0.1' : 'localhost'
                const url = `http://${host}:${(closing.address() as AddressInfo).port}/`
                const isolated = proxied
                    ? (env: Record<string, string>, run: (fresh: typeof import('./request')) => Promise<void>) =>
                          withIsolatedProxy(createTunnelingProxy(), run, env)
                    : withIsolatedRequestModule
                try {
                    await isolated(
                        {
                            EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_PER_SECOND: '0.001',
                            EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_BURST: '2',
                            EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_ENFORCED: enforced,
                            EXTERNAL_REQUEST_NEW_CONNECTIONS_EXEMPT_TEAMS: exemptTeams ?? '',
                        },
                        async (fresh) => {
                            require('./connection-rate-limiter').limitNewConnectionsWith(connectionLimitRedis, 5_000)
                            const answers = [...(lookups ?? [])]
                            jest.mocked(require('dns/promises').lookup).mockImplementation(() =>
                                lookupHangs ? new Promise(() => {}) : Promise.resolve(answers.shift() ?? addresses)
                            )
                            const {
                                fetchAttribution,
                            }: typeof import('./fetch-attribution') = require('./fetch-attribution')
                            const outcomes = []
                            for (const teamId of teams ?? range(3).map(() => undefined)) {
                                outcomes.push(
                                    await fetchAttribution
                                        .run({ teamId }, () => fresh.fetch(url))
                                        .then(
                                            (response) => response.status,
                                            (error) => error.code ?? error.name
                                        )
                                )
                            }

                            expect(outcomes).toEqual(expected)
                            if (expectedConnections !== undefined) {
                                expect(connections).toBe(expectedConnections)
                            }
                        }
                    )
                } finally {
                    closing.closeAllConnections()
                    closing.close()
                }
            }
        )

        test('fails a named tunnel but admits an IP literal once stalled lookups fill the enforced backlog', async () => {
            const closing = http.createServer((_req, res) => {
                res.setHeader('connection', 'close')
                res.end('ok')
            })
            await new Promise<void>((resolve) => closing.listen(0, '127.0.0.1', resolve))
            const port = (closing.address() as AddressInfo).port
            const url = `http://localhost:${port}/`
            try {
                await withIsolatedProxy(
                    createTunnelingProxy(),
                    async (fresh) => {
                        require('./connection-rate-limiter').limitNewConnectionsWith(connectionLimitRedis, 5_000)
                        const lookup = jest.mocked(require('dns/promises').lookup)
                        lookup.mockReturnValue(new Promise(() => {}))
                        await Promise.all(range(64).map(() => fresh.fetch(url).catch(() => undefined)))
                        const named = await fresh.fetch(url).catch((error) => error.code)
                        const literal = await fresh.fetch(`http://127.0.0.1:${port}/`)

                        expect([named, literal.status]).toEqual(['UND_ERR_CONNECT_TIMEOUT', 200])
                        expect(lookup).toHaveBeenCalledTimes(64)
                    },
                    {
                        EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_PER_SECOND: '1',
                        EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_BURST: '5',
                        EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_ENFORCED: 'true',
                    }
                )
            } finally {
                closing.closeAllConnections()
                closing.close()
            }
        })

        test('does not count lookups still inside the connect timeout toward the backlog', async () => {
            const closing = http.createServer((_req, res) => {
                res.setHeader('connection', 'close')
                res.end('ok')
            })
            await new Promise<void>((resolve) => closing.listen(0, '127.0.0.1', resolve))
            const url = `http://localhost:${(closing.address() as AddressInfo).port}/`
            try {
                await withIsolatedProxy(
                    createTunnelingProxy(),
                    async (fresh) => {
                        require('./connection-rate-limiter').limitNewConnectionsWith(connectionLimitRedis, 5_000)
                        const lookup = jest.mocked(require('dns/promises').lookup)
                        let answer: (addresses: { address: string; family: number }[]) => void = () => {}
                        lookup.mockReturnValue(new Promise((resolve) => (answer = resolve)))
                        const responses = Promise.all(range(65).map(() => fresh.fetch(url)))
                        for (let tick = 0; tick < 100 && lookup.mock.calls.length < 65; tick++) {
                            await new Promise((resolve) => setImmediate(resolve))
                        }
                        answer([ipv4])
                        const statuses = (await responses).map((response) => response.status)

                        expect(statuses).toEqual(range(65).map(() => 200))
                        expect(lookup).toHaveBeenCalledTimes(65)
                    },
                    {
                        EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_PER_SECOND: '1',
                        EXTERNAL_REQUEST_CONNECT_TIMEOUT_MS: '5000',
                    }
                )
            } finally {
                closing.closeAllConnections()
                closing.close()
            }
        })

        test.each([
            { enforced: 'true', expected: ['UND_ERR_CONNECT_TIMEOUT', 200], limited: 0 },
            { enforced: 'false', expected: [200, 200], limited: 1 },
        ])(
            'charges a late lookup only for a tunnel that opened, enforced $enforced',
            async ({ enforced, expected, limited }) => {
                const closing = http.createServer((_req, res) => {
                    res.setHeader('connection', 'close')
                    res.end('ok')
                })
                await new Promise<void>((resolve) => closing.listen(0, '127.0.0.1', resolve))
                const url = `http://localhost:${(closing.address() as AddressInfo).port}/`
                try {
                    await withIsolatedProxy(
                        createTunnelingProxy(),
                        async (fresh) => {
                            require('./connection-rate-limiter').limitNewConnectionsWith(connectionLimitRedis, 5_000)
                            let answerLate: (addresses: { address: string; family: number }[]) => void = () => {}
                            jest.mocked(require('dns/promises').lookup)
                                .mockReturnValueOnce(new Promise((resolve) => (answerLate = resolve)))
                                .mockResolvedValue([ipv4])
                            const late = await fresh
                                .fetch(url)
                                .then((response) => response.status)
                                .catch((error) => error.code)
                            answerLate([ipv4])
                            await new Promise((resolve) => setImmediate(resolve))
                            const next = await fresh.fetch(url)

                            const registry: typeof register = require('prom-client').register
                            const counted = (
                                await registry.getSingleMetric('node_request_connection_rate_limited_total')!.get()
                            ).values.reduce((sum, value) => sum + value.value, 0)

                            expect([late, next.status, counted]).toEqual([...expected, limited])
                        },
                        {
                            EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_PER_SECOND: '0.001',
                            EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_BURST: '1',
                            EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_ENFORCED: enforced,
                        }
                    )
                } finally {
                    closing.closeAllConnections()
                    closing.close()
                }
            }
        )

        test.each(['::a9fe:a9fe', 'fe80::1%eth-0'])(
            'refuses a proxied hostname that resolves to %s before the CONNECT',
            async (address) => {
                let connects = 0
                // A CONNECT that slips through gets a fast 502 instead of a dial to the internet.
                const proxy = http.createServer().on('connect', (_request, socket: net.Socket) => {
                    connects++
                    socket.end('HTTP/1.1 502 Bad Gateway\r\n\r\n')
                })
                await withIsolatedProxy(
                    proxy,
                    async (fresh) => {
                        require('./connection-rate-limiter').limitNewConnectionsWith(connectionLimitRedis, 5_000)
                        jest.mocked(require('dns/promises').lookup).mockResolvedValue([{ address, family: 6 }])

                        await expect(fresh.fetch('http://example.com/')).rejects.toThrow(
                            new fresh.SecureRequestError('Hostname is not allowed')
                        )
                        expect(connects).toBe(0)
                    },
                    { NODE_ENV: 'production', EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_PER_SECOND: '1' }
                )
            }
        )

        test('returns each address in a DNS answer once', async () => {
            await withIsolatedRequestModule(
                { EXTERNAL_REQUEST_NEW_CONNECTIONS_PER_IP_PER_SECOND: '1' },
                async (fresh) => {
                    require('./connection-rate-limiter').limitNewConnectionsWith(connectionLimitRedis, 5_000)
                    jest.mocked(require('dns/promises').lookup).mockResolvedValue([ipv4, ipv4, ...ipv4Mapped])
                    const result = await new Promise((resolve, reject) =>
                        fresh.httpStaticLookup('localhost', {}, (error, addresses) =>
                            error ? reject(error) : resolve(addresses)
                        )
                    )

                    expect(result).toEqual([ipv4])
                }
            )
        })
    })
})

type IsolatedRequest = {
    request: typeof import('./request')
    lookup: jest.Mock
    readNegativeCacheCounter: (result: string) => Promise<number>
}

// The DNS negative cache and the hosts file names are module state, so each case loads a fresh copy of request.ts.
async function withIsolatedRequest(run: (isolated: IsolatedRequest) => Promise<void>, hostsFile = '') {
    await jest.isolateModulesAsync(async () => {
        const actualFs = jest.requireActual('node:fs')
        jest.doMock('node:fs', () => ({
            ...actualFs,
            readFileSync: (path: string, ...args: unknown[]) =>
                path === '/etc/hosts' ? hostsFile : actualFs.readFileSync(path, ...args),
        }))
        const request: typeof import('./request') = require('./request')
        const lookup = jest.mocked(require('dns/promises').lookup)
        const registry: typeof register = require('prom-client').register
        const readNegativeCacheCounter = async (result: string): Promise<number> =>
            (await registry.getSingleMetric('node_dns_negative_cache_total')!.get()).values.find(
                (value) => value.labels.result === result
            )?.value ?? 0
        try {
            await run({ request, lookup, readNegativeCacheCounter })
        } finally {
            await request.closeSharedAgents(100)
        }
    })
}

const dnsError = (code: string): Error => Object.assign(new Error(`getaddrinfo ${code} example.com`), { code })

describe('DNS lookups', () => {
    it('resolves dotted hostnames as absolute names and leaves other names as given', async () => {
        await withIsolatedRequest(async ({ request, lookup }) => {
            lookup.mockResolvedValue([{ address: '1.1.1.1', family: 4 }])

            await request.raiseIfUserProvidedUrlUnsafe('https://example.com/path')
            await request.raiseIfUserProvidedUrlUnsafe('https://already-absolute.com./path')
            await request.raiseIfUserProvidedUrlUnsafe('https://1.1.1.1/path')
            await request.raiseIfUserProvidedUrlUnsafe('http://maildev:1080/path')
            await request.raiseIfUserProvidedUrlUnsafe('http://My.Alias.test:1080/path')

            expect(lookup.mock.calls.map(([hostname]) => hostname)).toEqual([
                'example.com.',
                'already-absolute.com.',
                '1.1.1.1',
                'maildev',
                'my.alias.test',
            ])
        }, '127.0.0.1 localhost\n# 10.0.0.9 commented.test\n10.1.2.3\tmy.alias.test other.alias.test\n')
    })

    it('skips the lookup for a hostname that recently returned ENOTFOUND', async () => {
        await withIsolatedRequest(async ({ request, lookup, readNegativeCacheCounter }) => {
            lookup.mockRejectedValue(dnsError('ENOTFOUND'))

            await expect(request.raiseIfUserProvidedUrlUnsafe('https://example.com')).rejects.toThrow(
                'Invalid hostname'
            )
            await expect(request.raiseIfUserProvidedUrlUnsafe('https://example.com')).rejects.toThrow(
                'Invalid hostname'
            )

            expect(lookup).toHaveBeenCalledTimes(1)
            expect(await readNegativeCacheCounter('hit')).toEqual(1)
        })
    })

    // A timeout can come from an overloaded resolver rather than from the hostname. Caching it would fail healthy
    // destinations for as long as the resolver stays slow.
    it.each(['EAI_AGAIN', 'ETIMEOUT'])('does not cache a %s failure', async (code) => {
        await withIsolatedRequest(async ({ request, lookup }) => {
            lookup.mockRejectedValue(dnsError(code))

            await expect(request.raiseIfUserProvidedUrlUnsafe('https://example.com')).rejects.toThrow()
            await expect(request.raiseIfUserProvidedUrlUnsafe('https://example.com')).rejects.toThrow()

            expect(lookup).toHaveBeenCalledTimes(2)
        })
    })
})

describe('legacyFetch', () => {
    beforeEach(() => {
        jest.setTimeout(1000)
        jest.mocked(dns.lookup).mockImplementation(realDnsLookup)
        // NOTE: We are testing production-only features hence the override
        process.env.NODE_ENV = 'production'
        delete process.env.DEBUG
    })

    describe('calls', () => {
        // By default security features are only enabled in production but for tests we want to enable them
        it('should raise if the URL is unsafe', async () => {
            await expect(legacyFetch('http://localhost')).rejects.toMatchInlineSnapshot(`[TypeError: fetch failed]`)
        })

        it('should raise if the URL is unknown', async () => {
            await expect(legacyFetch('http://unknown.domain.unknown')).rejects.toMatchInlineSnapshot(
                `[TypeError: fetch failed]`
            )
        })

        it('should successfully fetch from safe URLs', async () => {
            // Non-prod so the secure path allows the loopback test server (prod blocks private IPs).
            const originalNodeEnv = process.env.NODE_ENV
            process.env.NODE_ENV = 'test'
            try {
                const response = await legacyFetch(baseUrl)
                expect(response.ok).toBe(true)
            } finally {
                process.env.NODE_ENV = originalNodeEnv
            }
        })
    })

    describe('IPv4 address validation', () => {
        beforeEach(() => {
            jest.mocked(dns.lookup).mockClear()
        })

        it.each([
            ['0.0.0.0', 'This network'],
            ['0.1.2.3', 'This network'],
            ['127.0.0.1', 'Loopback'],
            ['127.1.2.3', 'Loopback'],
            ['169.254.0.1', 'Link-local'],
            ['169.254.1.2', 'Link-local'],
            ['255.255.255.255', 'Broadcast'],
            ['224.0.0.1', 'Non-unicast (multicast)'],
            ['192.168.1.1', 'Private network'],
            ['10.0.0.1', 'Private network'],
            ['172.16.0.1', 'Private network'],
        ])('should block requests to %s (%s)', async (ip) => {
            jest.mocked(dns.lookup).mockResolvedValue([{ address: ip, family: 4 }] as any)

            const err = await legacyFetch(`http://example.com`).catch((err) => {
                return err
            })

            expect(err.name).toBe('TypeError')
            expect(err.toString()).toContain('fetch failed')
            expect(err.cause.toString()).toContain('Hostname is not allowed')
        })
    })

    // NOTE: Skipped as this is mostly to validate against the new request implementation
    describe.skip('parallel requests execution', () => {
        jest.retryTimes(3, { logErrorsBeforeRetry: true })
        it('should execute requests in parallel', async () => {
            const start = performance.now()
            const timings: number[] = []
            const parallelRequests = 100

            const requests = range(parallelRequests).map(() =>
                legacyFetch('https://example.com').then(() => {
                    timings.push(performance.now() - start)
                })
            )

            await Promise.all(requests)

            expect(timings).toHaveLength(parallelRequests)

            // NOTE: Not the easiest thing to test - what we are testing is that the requests are executed in parallel
            // so the total time should be close to the time it takes to execute one request.
            // It's far from perfect but it at the very least caches
            const totalTime = performance.now() - start
            const firstTime = timings[0]

            expect(totalTime).toBeGreaterThan(firstTime - 100)
            expect(totalTime).toBeLessThan(firstTime + 100)
        })
    })
})

describe('_fetch response body handling', () => {
    // Use internalFetch to skip SSRF DNS checks which fail in CI, hitting the shared
    // local server (see top of file) to avoid flaky external services.
    it('should return response body via text()', async () => {
        const response = await internalFetch(baseUrl)
        const text = await response.text()
        expect(typeof text).toBe('string')
        expect(text.length).toBeGreaterThan(0)
        expect(response.status).toBe(200)
    })

    it('should parse response via json() when valid JSON', async () => {
        const response = await internalFetch(`${baseUrl}/get`)
        const json = await response.json()
        expect(json).toHaveProperty('url')
    })

    it('should return the same result on multiple text() calls', async () => {
        const response = await internalFetch(baseUrl)
        const first = await response.text()
        const second = await response.text()
        expect(first).toBe(second)
        expect(first.length).toBeGreaterThan(0)
    })

    it('should return the same result for concurrent text() calls', async () => {
        const response = await internalFetch(baseUrl)
        const [a, b] = await Promise.all([response.text(), response.text()])
        expect(a).toBe(b)
        expect(a.length).toBeGreaterThan(0)
    })

    it('should return empty string after dump() is called', async () => {
        const response = await internalFetch(baseUrl)
        await response.dump()
        expect(await response.text()).toBe('')
    })

    it('should return correct status code for error responses', async () => {
        const response = await internalFetch(`${baseUrl}/status/404`)
        expect(response.status).toBe(404)
    })

    it('should parse headers', async () => {
        const response = await internalFetch(baseUrl)
        expect(response.headers['content-type']).toBeDefined()
    })

    const streamedBodyBytes = range(50).reduce((total, i) => total + JSON.stringify({ id: i }).length + 1, 0)

    it.each([
        ['under the limit', streamedBodyBytes + 1, false],
        ['exactly at the limit', streamedBodyBytes, false],
        ['over the limit', streamedBodyBytes - 1, true],
    ])('caps a streamed body %s', async (_name, maxResponseBytes, rejects) => {
        const response = await internalFetch(`${baseUrl}/stream/50`, { maxResponseBytes })
        if (rejects) {
            await expect(response.text()).rejects.toBeInstanceOf(ResponseTooLargeError)
        } else {
            expect(await response.text()).toHaveLength(streamedBodyBytes)
        }
    })

    it.each([
        ['uncapped', undefined],
        ['capped', 1024],
    ])('strips a leading BOM from a %s body', async (_name, maxResponseBytes) => {
        const response = await internalFetch(`${baseUrl}/bom`, { maxResponseBytes })
        expect(await response.json()).toEqual({ ok: true })
    })

    it('should fully read streamed/chunked response bodies', async () => {
        const response = await internalFetch(`${baseUrl}/stream/50`)
        const text = await response.text()
        const lines = text.trim().split('\n')
        expect(lines.length).toBe(50)
        for (const line of lines) {
            expect(() => parseJSON(line)).not.toThrow()
        }
    })
})
