import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const {
    mockBodyReadsInc,
    mockCacheEventsInc,
    mockManifestEntriesSet,
    mockRevalidationDurationStartTimer,
    mockRevalidationDurationStop,
    mockRevalidationsInc,
} = vi.hoisted(() => {
    const stop = vi.fn()
    return {
        mockBodyReadsInc: vi.fn(),
        mockCacheEventsInc: vi.fn(),
        mockManifestEntriesSet: vi.fn(),
        mockRevalidationDurationStartTimer: vi.fn(() => stop),
        mockRevalidationDurationStop: stop,
        mockRevalidationsInc: vi.fn(),
    }
})

vi.mock('@/hono/metrics', () => ({
    contextMillBodyReadsTotal: { inc: mockBodyReadsInc },
    contextMillCacheEventsTotal: { inc: mockCacheEventsInc },
    contextMillManifestEntries: { set: mockManifestEntriesSet },
    contextMillRevalidationDurationSeconds: { startTimer: mockRevalidationDurationStartTimer },
    contextMillRevalidationsTotal: { inc: mockRevalidationsInc },
}))

vi.mock('@/resources/internals', () => ({
    fetchAndExtractEntries: vi.fn(),
}))

vi.mock('@/resources', () => ({
    getPromptsFromManifest: vi.fn(),
}))

vi.mock('@/resources/ui-apps.generated', async (importOriginal) => importOriginal())
vi.mock('@/resources/ui-apps', async (importOriginal) => importOriginal())

import type { RedisLike } from '@/hono/cache/RedisCache'
import { REVALIDATE_DEADLINE_MS, REVALIDATE_INTERVAL_MS, ResourceCatalog } from '@/hono/resource-catalog'
import { getPromptsFromManifest } from '@/resources'
import { fetchAndExtractEntries } from '@/resources/internals'
import type { ContextMillResource } from '@/resources/manifest-types'

import { makeRedisRateLimitStubs } from './helpers/redis-rate-limit-stubs'
import { makeSharedBlobRedisStubs } from './helpers/shared-blob-redis-stubs'

const mockEnv = {
    MCP_APPS_BASE_URL: 'https://apps.test',
    POSTHOG_MCP_APPS_ANALYTICS_BASE_URL: undefined,
} as any

interface MockRedis extends RedisLike {
    _store: Map<string, string>
}

function createMockRedis(): MockRedis {
    const store = new Map<string, string>()
    return {
        get: vi.fn(async (key: string) => store.get(key) ?? null),
        set: vi.fn(async (key: string, value: string, ...args: (string | number)[]) => {
            const isNx = args.includes('NX')
            if (isNx && store.has(key)) {
                return null
            }
            store.set(key, value)
            return 'OK'
        }),
        del: vi.fn(async (...keys: string[]) => {
            let count = 0
            for (const k of keys) {
                if (store.delete(k)) {
                    count++
                }
            }
            return count
        }),
        scan: vi.fn(async () => ['0', []] as [string, string[]]),
        ...makeRedisRateLimitStubs(),
        ...makeSharedBlobRedisStubs(store),
        _store: store,
    }
}

function makeEntry(suffix: string): ContextMillResource {
    return {
        id: `id-${suffix}`,
        name: `name-${suffix}`,
        uri: `posthog://${suffix}`,
        resource: {
            mimeType: 'text/plain',
            description: `${suffix} desc`,
            text: `content of ${suffix}`,
        },
    }
}

const MANIFEST_CURRENT_KEY = 'mcp:shared-blob:{context-mill:manifest}:v3:current'

describe('ResourceCatalog', () => {
    let redis: MockRedis

    beforeEach(() => {
        vi.clearAllMocks()
        mockRevalidationDurationStop.mockClear()
        redis = createMockRedis()
        vi.useFakeTimers({ toFake: ['Date'] })
    })

    afterEach(() => {
        vi.useRealTimers()
        vi.mocked(fetchAndExtractEntries).mockReset()
    })

    describe('warmup and resource listing', () => {
        it('serves slim metadata for context-mill resources after warmup', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({
                entries: [makeEntry('guide'), makeEntry('faq')],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([
                {
                    name: 'greet',
                    title: 'Greet',
                    description: 'A greeting',
                    messages: [{ role: 'user', content: { type: 'text', text: 'hi' } }],
                },
            ] as any)

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const { resources } = catalog.getResourcesList()
            const names = resources.map((r) => r.name)
            expect(names).toContain('name-guide')
            expect(names).toContain('name-faq')
            // List endpoint must not carry body text.
            expect(resources.every((r) => !('text' in r))).toBe(true)

            const { prompts } = catalog.getPromptsList()
            expect(prompts).toHaveLength(1)
            expect(prompts[0]!.name).toBe('greet')
            expect(mockRevalidationsInc).toHaveBeenCalledWith({
                source: 'warmup',
                status: 'success',
                result: 'cold_refresh',
            })
            expect(mockRevalidationDurationStartTimer).toHaveBeenCalledWith({ source: 'warmup' })
            expect(mockRevalidationDurationStop).toHaveBeenCalledWith({ source: 'warmup', status: 'success' })
            expect(mockManifestEntriesSet).toHaveBeenCalledWith(2)
        })

        it('pre-merges resource list so getResourcesList returns a stable array', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({
                entries: [makeEntry('a')],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const list1 = catalog.getResourcesList().resources
            const list2 = catalog.getResourcesList().resources
            expect(list1).toBe(list2)
        })

        it.each([
            [['none'], []],
            [['skills'], ['posthog://skills/feature-flags/react', 'posthog://skills/logs/python']],
            [['feature-flags'], ['posthog://skills/feature-flags/react']],
            [
                ['feature-flags', 'docs'],
                ['posthog://skills/feature-flags/react', 'posthog://docs/identify-users'],
            ],
            [['unknown-group'], []],
        ])('lists only the resources in the %j groups', async (groups, expected) => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({
                entries: [
                    makeEntry('skills/feature-flags/react'),
                    makeEntry('skills/logs/python'),
                    makeEntry('docs/identify-users'),
                ],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            expect(catalog.getResourcesList(groups).resources.map((r) => r.uri)).toEqual(expected)
        })

        it('lists only UI apps for the apps group', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({
                entries: [makeEntry('skills/logs/python')],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const uris = catalog.getResourcesList(['apps']).resources.map((r) => r.uri)
            expect(uris.length).toBeGreaterThan(0)
            expect(uris.every((uri) => uri.startsWith('ui://posthog/'))).toBe(true)
        })

        it('lists the Visual Review artifact source in its CSP metadata', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({ entries: [], omnibusSkillsArchive: null })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const listed = catalog
                .getResourcesList()
                .resources.find((r) => r.uri === 'ui://posthog/visual-review-snapshots.html')
            const uiMeta = listed?._meta?.ui as { csp?: { resourceDomains?: string[] } } | undefined

            expect(uiMeta?.csp?.resourceDomains).toContain(
                'https://s3.us-east-1.amazonaws.com/posthog-cloud-prod-us-east-1-app-assets/visual_review/'
            )
        })

        it('asks the host for clipboard access for the get-started card only', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({ entries: [], omnibusSkillsArchive: null })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const permissions = (uri: string): unknown =>
                (
                    catalog.getResourcesList().resources.find((r) => r.uri === uri)?._meta?.ui as {
                        permissions?: unknown
                    }
                )?.permissions

            expect([permissions('ui://posthog/get-started.html'), permissions('ui://posthog/debug.html')]).toEqual([
                { clipboardWrite: {} },
                undefined,
            ])
        })

        it('revalidates context-mill resources on demand', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValueOnce({
                entries: [makeEntry('old')],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            redis._store.delete(MANIFEST_CURRENT_KEY)
            vi.mocked(fetchAndExtractEntries).mockResolvedValueOnce({
                entries: [makeEntry('new')],
                omnibusSkillsArchive: null,
            })
            vi.advanceTimersByTime(REVALIDATE_INTERVAL_MS)

            await catalog.revalidateContextMillResources('initialize')

            const names = catalog.getResourcesList().resources.map((r) => r.name)
            expect(names).toContain('name-new')
            expect(names).not.toContain('name-old')
            expect(mockRevalidationsInc).toHaveBeenCalledWith({
                source: 'initialize',
                status: 'success',
                result: 'cold_refresh',
            })
        })

        it.each([
            [REVALIDATE_INTERVAL_MS - 1, 'name-old'],
            [REVALIDATE_INTERVAL_MS, 'name-new'],
        ])('re-reads the shared manifest only after the interval (%i ms later)', async (elapsedMs, expectedName) => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValueOnce({
                entries: [makeEntry('old')],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])
            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()
            redis._store.delete(MANIFEST_CURRENT_KEY)
            vi.mocked(fetchAndExtractEntries).mockResolvedValueOnce({
                entries: [makeEntry('new')],
                omnibusSkillsArchive: null,
            })

            vi.advanceTimersByTime(elapsedMs)
            await catalog.revalidateContextMillResources('initialize')

            expect(catalog.getResourcesList().resources.map((r) => r.name)).toContain(expectedName)
        })

        it('shares one refresh between handshakes that arrive together', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({
                entries: [makeEntry('a')],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])
            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()
            redis._store.delete(MANIFEST_CURRENT_KEY)
            vi.advanceTimersByTime(REVALIDATE_INTERVAL_MS)

            await Promise.all([
                catalog.revalidateContextMillResources('initialize'),
                catalog.revalidateContextMillResources('initialize'),
            ])

            expect(mockRevalidationsInc.mock.calls.filter(([labels]) => labels.source === 'initialize')).toHaveLength(1)
        })

        it('stops holding handshakes on a stalled refresh after the deadline', async () => {
            vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'] })
            vi.mocked(fetchAndExtractEntries)
                .mockResolvedValueOnce({ entries: [makeEntry('stable')], omnibusSkillsArchive: null })
                .mockImplementationOnce(() => new Promise(() => {}))
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])
            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()
            redis._store.delete(MANIFEST_CURRENT_KEY)
            vi.advanceTimersByTime(REVALIDATE_INTERVAL_MS)

            let settled = false
            void catalog.revalidateContextMillResources('initialize').then(() => {
                settled = true
            })
            await vi.advanceTimersByTimeAsync(REVALIDATE_DEADLINE_MS)

            expect({
                settled,
                names: catalog.getResourcesList().resources.map((r) => r.name),
            }).toEqual({ settled: true, names: expect.arrayContaining(['name-stable']) })
        })

        it('starts no second download while one is stalled, even with nothing to serve', async () => {
            vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'] })
            const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
            try {
                vi.mocked(fetchAndExtractEntries)
                    .mockRejectedValueOnce(new Error('network'))
                    .mockImplementation(() => new Promise(() => {}))
                vi.mocked(getPromptsFromManifest).mockResolvedValue([])
                const catalog = new ResourceCatalog(mockEnv, redis)
                await catalog.warmup()
                void catalog.revalidateContextMillResources('initialize')
                await vi.advanceTimersByTimeAsync(REVALIDATE_DEADLINE_MS)

                let settled = false
                void catalog.revalidateContextMillResources('initialize').then(() => {
                    settled = true
                })
                await vi.advanceTimersByTimeAsync(60_000)

                expect({ settled, downloads: vi.mocked(fetchAndExtractEntries).mock.calls.length }).toEqual({
                    settled: true,
                    downloads: 2,
                })
            } finally {
                consoleError.mockRestore()
            }
        })

        it.each([
            ['waits for the interval when it has resources to serve', true, 'name-stable'],
            ['retries at once when it has nothing to serve', false, 'name-new'],
        ])('after a failed refresh, %s', async (_case, warmupSucceeds, expectedName) => {
            const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
            try {
                vi.mocked(getPromptsFromManifest).mockResolvedValue([])
                if (warmupSucceeds) {
                    vi.mocked(fetchAndExtractEntries)
                        .mockResolvedValueOnce({ entries: [makeEntry('stable')], omnibusSkillsArchive: null })
                        .mockRejectedValueOnce(new Error('network'))
                } else {
                    vi.mocked(fetchAndExtractEntries).mockRejectedValueOnce(new Error('network'))
                }
                const catalog = new ResourceCatalog(mockEnv, redis)
                await catalog.warmup()
                if (warmupSucceeds) {
                    redis._store.delete(MANIFEST_CURRENT_KEY)
                    vi.advanceTimersByTime(REVALIDATE_INTERVAL_MS)
                    await catalog.revalidateContextMillResources('initialize')
                }
                vi.mocked(fetchAndExtractEntries).mockResolvedValueOnce({
                    entries: [makeEntry('new')],
                    omnibusSkillsArchive: null,
                })

                await catalog.revalidateContextMillResources('initialize')

                expect(catalog.getResourcesList().resources.map((r) => r.name)).toContain(expectedName)
            } finally {
                consoleError.mockRestore()
            }
        })

        it('keeps existing context-mill resources when revalidation fails', async () => {
            const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
            try {
                vi.mocked(fetchAndExtractEntries).mockResolvedValueOnce({
                    entries: [makeEntry('stable')],
                    omnibusSkillsArchive: null,
                })
                vi.mocked(getPromptsFromManifest).mockResolvedValue([])

                const catalog = new ResourceCatalog(mockEnv, redis)
                await catalog.warmup()

                redis._store.delete(MANIFEST_CURRENT_KEY)
                vi.mocked(fetchAndExtractEntries).mockRejectedValueOnce(new Error('network'))
                vi.advanceTimersByTime(REVALIDATE_INTERVAL_MS)

                await catalog.revalidateContextMillResources('initialize')

                expect(catalog.getResourcesList().resources.map((r) => r.name)).toContain('name-stable')
                expect(mockRevalidationsInc).toHaveBeenCalledWith({
                    source: 'initialize',
                    status: 'error',
                    result: 'error',
                })
                expect(mockRevalidationDurationStop).toHaveBeenCalledWith({ source: 'initialize', status: 'error' })
                expect(consoleError).toHaveBeenCalledWith(
                    '[ResourceCatalog] Failed to revalidate context-mill resources:',
                    expect.any(Error)
                )
            } finally {
                consoleError.mockRestore()
            }
        })
    })

    describe('readResource', () => {
        it('includes the Visual Review artifact source in its CSP metadata', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({ entries: [], omnibusSkillsArchive: null })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const result = await catalog.readResource({ uri: 'ui://posthog/visual-review-snapshots.html' })
            const uiMeta = result.contents[0]?._meta?.ui as { csp?: { resourceDomains?: string[] } } | undefined

            expect(uiMeta?.csp?.resourceDomains).toContain(
                'https://s3.us-east-1.amazonaws.com/posthog-cloud-prod-us-east-1-app-assets/visual_review/'
            )
        })

        it('lazy-loads a context-mill body from Redis on first read', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({
                entries: [makeEntry('doc')],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const result = await catalog.readResource({ uri: 'posthog://doc' })
            expect(result.contents).toHaveLength(1)
            const content = result.contents[0]! as { uri: string; text: string; mimeType: string }
            expect(content.text).toBe('content of doc')
            expect(content.uri).toBe('posthog://doc')
        })

        it("reads a skill's former URI, and lists only the skill's own", async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({
                entries: [
                    makeEntry('skills/new/all'),
                    { ...makeEntry('skills/old/all'), aliasOf: 'id-skills/new/all' },
                ],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])
            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const listed = catalog.getResourcesList().resources.map((resource) => resource.uri)
            const read = await catalog.readResource({ uri: 'posthog://skills/old/all' })

            expect(listed).toContain('posthog://skills/new/all')
            expect(listed).not.toContain('posthog://skills/old/all')
            expect(read.contents).toEqual([expect.objectContaining({ text: 'content of skills/old/all' })])
        })

        it('returns empty contents for unknown URI', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({ entries: [], omnibusSkillsArchive: null })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const result = await catalog.readResource({ uri: 'posthog://nonexistent' })
            expect(result.contents).toEqual([])
        })

        it('returns empty contents when a body has aged out without triggering a refresh', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({
                entries: [makeEntry('doc')],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            // Drop the body key. The read should acknowledge the removal —
            // the resource has aged out — without triggering any upstream
            // refresh. The slim manifest is left in place; the LLM client's
            // context-window cache is the source of truth for what it knows.
            for (const key of Array.from(redis._store.keys())) {
                if (key.startsWith('mcp:shared-blob:context-mill:body:')) {
                    redis._store.delete(key)
                }
            }
            vi.mocked(fetchAndExtractEntries).mockClear()

            const result = await catalog.readResource({ uri: 'posthog://doc' })
            expect(result.contents).toEqual([])

            // No refresh fired on the miss path.
            await new Promise((r) => setTimeout(r, 20))
            expect(vi.mocked(fetchAndExtractEntries)).not.toHaveBeenCalled()
        })
    })

    describe('getPrompt', () => {
        it('returns messages for a known prompt name', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({ entries: [], omnibusSkillsArchive: null })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([
                {
                    name: 'test-prompt',
                    title: 'T',
                    description: 'D',
                    messages: [{ role: 'user', content: { type: 'text', text: 'hello' } }],
                },
            ] as any)

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const result = catalog.getPrompt({ name: 'test-prompt' })
            expect(result.messages).toHaveLength(1)
        })

        it('returns empty messages for unknown prompt', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({ entries: [], omnibusSkillsArchive: null })
            vi.mocked(getPromptsFromManifest).mockResolvedValue([])

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const result = catalog.getPrompt({ name: 'nope' })
            expect(result.messages).toEqual([])
        })
    })

    describe('error resilience', () => {
        it('continues serving prompts when resource fetch fails', async () => {
            vi.mocked(fetchAndExtractEntries).mockRejectedValue(new Error('network'))
            vi.mocked(getPromptsFromManifest).mockResolvedValue([
                { name: 'p', title: 'P', description: 'D', messages: [] },
            ] as any)

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            const names = catalog.getResourcesList().resources.map((r) => r.name)
            expect(names).not.toContain('name-guide')
            expect(catalog.getPromptsList().prompts).toHaveLength(1)
        })

        it('continues serving resources when prompt fetch fails', async () => {
            vi.mocked(fetchAndExtractEntries).mockResolvedValue({
                entries: [makeEntry('r')],
                omnibusSkillsArchive: null,
            })
            vi.mocked(getPromptsFromManifest).mockRejectedValue(new Error('fail'))

            const catalog = new ResourceCatalog(mockEnv, redis)
            await catalog.warmup()

            expect(catalog.getResourcesList().resources.map((r) => r.name)).toContain('name-r')
            expect(catalog.getPromptsList().prompts).toEqual([])
        })
    })
})
