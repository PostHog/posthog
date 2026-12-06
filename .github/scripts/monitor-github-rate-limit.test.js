// Run with: node --test .github/scripts/monitor-github-rate-limit.test.js

const { describe, it, beforeEach } = require('node:test')
const assert = require('node:assert/strict')

const monitor = require('./monitor-github-rate-limit')

const T_BASE = new Date('2026-04-27T18:00:00Z')
const T_BASE_SECONDS = Math.floor(T_BASE.getTime() / 1000)

const snapshot = ({ remaining, limit, resetSecondsFromBase = 1800 }) => ({
    remaining,
    limit,
    used: limit - remaining,
    reset: T_BASE_SECONDS + resetSecondsFromBase,
})

// Minimal call-recording mock (no jest in the node:test runner).
function recordingFn(impl) {
    const fn = (...args) => {
        fn.calls.push(args)
        return impl ? impl(...args) : undefined
    }
    fn.calls = []
    return fn
}

// Subset match: every key in `expected` must deep-equal the same key in
// `actual` (node:test has no jest-style toMatchObject).
function assertMatch(actual, expected, path = '') {
    for (const [key, want] of Object.entries(expected)) {
        const got = actual == null ? undefined : actual[key]
        const at = path ? `${path}.${key}` : key
        if (want && typeof want === 'object') {
            assertMatch(got, want, at)
        } else {
            assert.equal(got, want, `mismatch at ${at}`)
        }
    }
}

const calledWith = (fn, ...expected) =>
    fn.calls.some((args) => args.length === expected.length && args.every((a, i) => a === expected[i]))
const calledWithStringContaining = (fn, sub) =>
    fn.calls.some((args) => args.some((a) => typeof a === 'string' && a.includes(sub)))

const createGithubMock = (resources) => ({
    rest: { rateLimit: { get: () => Promise.resolve({ data: { resources } }) } },
})

const createCore = () => ({ info: recordingFn(), warning: recordingFn(), setOutput: recordingFn() })

const captureAnswer = (result, details) => (_url, opts) =>
    Promise.resolve(
        new Response(JSON.stringify({ results: { [sentEvent(opts).uuid]: { result, details } } }), { status: 200 })
    )
const fetchOk = (url, opts) => captureAnswer('ok')(url, opts)

const sentEvent = (opts) => JSON.parse(opts.body).batch[0]

const context = { repo: { owner: 'PostHog', repo: 'posthog' } }

describe('monitor-github-rate-limit', () => {
    beforeEach(() => {
        delete process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN
    })

    it('emits one event per resource with the expected payload shape', async () => {
        process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN = 'devex-key'
        const captured = []
        const fetchMock = recordingFn((_url, opts) => {
            captured.push(sentEvent(opts))
            return fetchOk(_url, opts)
        })
        const github = createGithubMock({
            core: snapshot({ remaining: 3000, limit: 15000, resetSecondsFromBase: 600 }),
            graphql: snapshot({ remaining: 5000, limit: 5000 }),
        })
        const core = createCore()

        await monitor({ github, context, core }, { now: () => T_BASE, fetch: fetchMock })

        assert.equal(captured.length, 2)
        const [url, opts] = fetchMock.calls[0]
        assert.equal(url, 'https://us.i.posthog.com/i/v1/analytics/events')
        assertMatch(opts.headers, {
            Authorization: 'Bearer devex-key',
            'Content-Type': 'application/json',
            'User-Agent': 'posthog-ci-rate-limit-monitor/1.0',
            'PostHog-Sdk-Info': 'posthog-ci-rate-limit-monitor/1.0',
            'PostHog-Attempt': '1',
        })
        const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
        assert.match(opts.headers['PostHog-Request-Id'], uuid)
        assert.match(captured[0].uuid, uuid)
        assert.notEqual(captured[0].uuid, captured[1].uuid)
        assert.equal(JSON.parse(opts.body).created_at, opts.headers['PostHog-Request-Timestamp'])
        assertMatch(captured[0], {
            timestamp: T_BASE.toISOString(),
            event: 'github_rate_limit_observed',
            distinct_id: 'PostHog/posthog',
            properties: {
                resource: 'core',
                used: 12000,
                remaining: 3000,
                limit: 15000,
                source: 'github_token',
                reset_in_seconds: 600,
            },
        })
        assert.ok(Math.abs(captured[0].properties.utilization - 12000 / 15000) < 1e-9)
        assert.ok(calledWith(core.setOutput, 'emitted', '2'))
    })

    it('tags emissions with the offload bucket source when overridden', async () => {
        process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN = 'devex-key'
        const captured = []
        const fetchMock = recordingFn((_url, opts) => {
            captured.push(sentEvent(opts))
            return fetchOk(_url, opts)
        })
        const github = createGithubMock({ core: snapshot({ remaining: 14500, limit: 15000 }) })
        const core = createCore()

        await monitor({ github, context, core }, { now: () => T_BASE, fetch: fetchMock, source: 'posthog-devex-general' })

        assertMatch(captured[0].properties, {
            resource: 'core',
            remaining: 14500,
            limit: 15000,
            source: 'posthog-devex-general',
        })
    })

    for (const spent of [false, true]) {
        it(`reads the core bucket from response headers when the bucket is ${spent ? 'spent' : 'healthy'}`, async () => {
            process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN = 'devex-key'
            const captured = []
            const fetchMock = recordingFn((_url, opts) => {
                captured.push(sentEvent(opts))
                return fetchOk(_url, opts)
            })
            const used = spent ? 15000 : 8030
            const headers = {
                'x-ratelimit-limit': '15000',
                'x-ratelimit-remaining': String(15000 - used),
                'x-ratelimit-used': String(used),
                'x-ratelimit-reset': String(T_BASE_SECONDS + 600),
            }
            const response = {
                headers,
                data: spent
                    ? { message: 'API rate limit exceeded' }
                    : { repositories: [{ full_name: 'PostHog/posthog-js' }, { full_name: 'PostHog/posthog' }] },
            }
            const github = {
                // /rate_limit reads zero for this token, so the probe must never consult it.
                rest: { rateLimit: { get: () => Promise.resolve({ data: { resources: { core: snapshot({ remaining: 15000, limit: 15000 }) } } }) } },
                request: () => (spent ? Promise.reject(Object.assign(new Error('403'), { response })) : Promise.resolve(response)),
            }

            await monitor(
                { github, context, core: createCore() },
                { now: () => T_BASE, fetch: fetchMock, source: 'depot_ambient', probe: 'headers' }
            )

            assert.equal(captured.length, 1)
            assertMatch(captured[0].properties, {
                resource: 'core',
                used,
                remaining: 15000 - used,
                limit: 15000,
                reset_in_seconds: 600,
                source: 'depot_ambient',
                installation_repositories: spent ? null : 'PostHog/posthog,PostHog/posthog-js',
            })
        })
    }

    for (const [name, failedAnswer, message] of [
        ['a failed request', () => Promise.resolve(new Response('boom', { status: 500 })), 'capture 500: boom'],
        ['an event capture dropped', captureAnswer('drop', 'invalid_options'), 'capture drop (invalid_options)'],
        ['an event capture asks to retry', captureAnswer('retry', 'kafka_unavailable'), 'capture retry'],
        ['an unreadable response', () => Promise.resolve(new Response('not json', { status: 200 })), 'capture unconfirmed'],
        ['a response without the event', () => Promise.resolve(new Response('{"results":{}}', { status: 200 })), 'capture unconfirmed'],
    ]) {
        it(`counts ${name} as a failure without aborting later emissions`, async () => {
            process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN = 'devex-key'
            let calls = 0
            const fetchMock = recordingFn((url, opts) => (++calls === 1 ? failedAnswer(url, opts) : fetchOk(url, opts)))
            const github = createGithubMock({
                core: snapshot({ remaining: 3000, limit: 15000 }),
                graphql: snapshot({ remaining: 4000, limit: 5000 }),
            })
            const core = createCore()

            await monitor({ github, context, core }, { now: () => T_BASE, fetch: fetchMock })

            assert.ok(calledWith(core.setOutput, 'emitted', '1'))
            assert.ok(calledWith(core.setOutput, 'failures', '1'))
            assert.ok(calledWithStringContaining(core.warning, message))
        })
    }

    it('counts a stored event as emitted when capture answers with a warning', async () => {
        process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN = 'devex-key'
        const fetchMock = recordingFn(captureAnswer('warning', 'personless'))
        const github = createGithubMock({ core: snapshot({ remaining: 3000, limit: 15000 }) })
        const core = createCore()

        await monitor({ github, context, core }, { now: () => T_BASE, fetch: fetchMock })

        assert.ok(calledWith(core.setOutput, 'emitted', '1'))
        assert.ok(calledWith(core.setOutput, 'failures', '0'))
    })

    it('captures the triggering event context on each sample', async () => {
        process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN = 'devex-key'
        const captured = []
        const fetchMock = recordingFn((_url, opts) => {
            captured.push(sentEvent(opts))
            return fetchOk(_url, opts)
        })
        const github = createGithubMock({ core: snapshot({ remaining: 3000, limit: 15000 }) })
        const core = createCore()
        const prContext = {
            repo: { owner: 'PostHog', repo: 'posthog' },
            eventName: 'pull_request',
            payload: {
                action: 'synchronize',
                pull_request: {
                    number: 12345,
                    head: { ref: 'feature/foo' },
                    user: { login: 'octocat' },
                    changed_files: 7,
                    additions: 120,
                    deletions: 4,
                },
            },
        }

        await monitor({ github, context: prContext, core }, { now: () => T_BASE, fetch: fetchMock })

        assertMatch(captured[0].properties, {
            trigger_event: 'pull_request',
            trigger_action: 'synchronize',
            head_ref: 'feature/foo',
            pr_number: 12345,
            pr_author: 'octocat',
            pr_changed_files: 7,
            pr_additions: 120,
            pr_deletions: 4,
        })
    })

    for (const [eventName, payload, expectedRef] of [
        ['push', { ref: 'refs/heads/master' }, 'master'],
        ['schedule', {}, null],
        ['workflow_dispatch', {}, null],
    ]) {
        it(`buildTrigger nulls PR fields and resolves head_ref for non-PR event ${eventName}`, () => {
            assertMatch(monitor.buildTrigger({ eventName, payload }), {
                trigger_event: eventName,
                trigger_action: null,
                head_ref: expectedRef,
                pr_number: null,
                pr_author: null,
                pr_changed_files: null,
                pr_additions: null,
                pr_deletions: null,
            })
        })
    }

    // The `configured` flag is the whole reason this isn't just `!minted`: the
    // Apps are rolled out one org secret at a time, so an App with no secrets
    // yet reports exactly like one whose credential broke. Collapsing the two
    // would alert on every run until the last secret landed.
    for (const [configured, minted, expectedEmissions] of [
        [true, false, 1],
        [true, true, 0],
        [false, false, 0],
    ]) {
        it(`emits ${expectedEmissions} mint failure(s) when configured=${configured} minted=${minted}`, async () => {
            process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN = 'devex-key'
            const captured = []
            const fetchMock = recordingFn((_url, opts) => {
                captured.push(sentEvent(opts))
                return fetchOk(_url, opts)
            })
            const core = createCore()

            const failed = await monitor.reportMintFailures(
                { context, core },
                {
                    mints: [{ source: 'posthog-setup-actions', configured, minted }],
                    now: () => T_BASE,
                    fetch: fetchMock,
                }
            )

            assert.equal(captured.length, expectedEmissions)
            assert.equal(failed.length, expectedEmissions)
            assert.ok(calledWith(core.setOutput, 'mint_failures', String(expectedEmissions)))
        })
    }

    it('names the broken bucket in the mint failure payload', async () => {
        process.env.POSTHOG_DEVEX_PROJECT_API_TOKEN = 'devex-key'
        const captured = []
        const fetchMock = recordingFn((_url, opts) => {
            captured.push(sentEvent(opts))
            return fetchOk(_url, opts)
        })
        const core = createCore()

        await monitor.reportMintFailures(
            { context, core },
            {
                mints: [
                    { source: 'posthog-tests', configured: true, minted: true },
                    { source: 'posthog-paths-filter', configured: true, minted: false },
                ],
                now: () => T_BASE,
                fetch: fetchMock,
            }
        )

        assert.equal(captured.length, 1)
        assertMatch(captured[0], {
            event: 'github_app_token_mint_failed',
            distinct_id: 'PostHog/posthog',
            properties: { repo: 'PostHog/posthog', source: 'posthog-paths-filter' },
        })
    })

    it('skips emission when devex token is not configured', async () => {
        const fetchMock = recordingFn(fetchOk)
        const github = createGithubMock({ core: snapshot({ remaining: 1, limit: 15000 }) })
        const core = createCore()

        await monitor({ github, context, core }, { now: () => T_BASE, fetch: fetchMock })

        assert.equal(fetchMock.calls.length, 0)
        assert.ok(calledWithStringContaining(core.warning, 'POSTHOG_DEVEX_PROJECT_API_TOKEN'))
    })
})
