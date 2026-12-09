import { afterEach, describe, expect, it, vi } from 'vitest'

import { MemoryCache } from '@/lib/cache/MemoryCache'
import { evaluateFeatureFlags, type FlagEvaluation, resolveFeatureFlagOverrides } from '@/lib/posthog/flags'
import createFeatureFlagHooks, {
    AUTO_RELEASE_NOTE,
    BATCH_NOTE,
    CLIENT_CHECK_NOTE,
    DEVICE_CHECK_NOTE,
    FULL_ROLLOUT_NOTE,
    NEXT_STEP_TAIL,
    NO_AUDIENCE_NOTE,
    OFF_CHECK_NOTE,
    OFF_FLAG_NOTE,
    OFF_KILL_SWITCH_NOTE,
    ON_CHECK_NOTE,
    PARTIAL_ROLLOUT_NOTE,
    RELEASE_SUGGESTIONS_NOTE,
    RELEASE_SUGGESTIONS_TIMEOUT_MS,
    SCHEDULE_TIME_ZONE_NOTE,
} from '@/tools/featureFlags/createFeatureFlagHooks'
import { FEATURE_FLAGS_LAUNCH_FLAG, LAUNCH_FLAG_TIMEOUT_MS } from '@/tools/featureFlags/launchFlag'
import type { Context, State } from '@/tools/types'

vi.mock('@/lib/posthog/flags', () => ({
    evaluateFeatureFlags: vi.fn(async () => ({ flags: {}, payloads: {} })),
    resolveFeatureFlagOverrides: vi.fn(() => ({})),
}))

const reportExposure = vi.fn()

function launchFlagEvaluatesTo(value: boolean): void {
    vi.mocked(evaluateFeatureFlags).mockResolvedValue({
        flags: { [FEATURE_FLAGS_LAUNCH_FLAG]: value },
        payloads: {},
        reportExposure,
    })
}

const FLAG = { id: 42, key: 'checkout-redesign', filters: { groups: [{ properties: [], rollout_percentage: 100 }] } }
const SUGGESTION = { id: 'release-1', name: 'Checkout redesign', matched_terms: ['checkout', 'redesign'] }

function contextWith(request: (opts: { path: string; signal?: AbortSignal }) => Promise<unknown>): {
    context: Context
    request: ReturnType<typeof vi.fn>
} {
    const requestMock = vi.fn(request)
    const context = {
        stateManager: {
            getProjectId: async () => '7',
            getAnalyticsContext: async () => ({ organizationId: 'org-1', projectUuid: 'project-1' }),
        },
        getDistinctId: async () => 'user-1',
        api: { request: requestMock },
    } as unknown as Context
    return { context, request: requestMock }
}

const OFF_NOTE = OFF_FLAG_NOTE + SCHEDULE_TIME_ZONE_NOTE + OFF_CHECK_NOTE + NEXT_STEP_TAIL

describe('createFeatureFlagHooks.afterResponse', () => {
    afterEach(() => {
        vi.useRealTimers()
    })

    it.each([
        { autoRelease: false, note: RELEASE_SUGGESTIONS_NOTE },
        { autoRelease: true, note: RELEASE_SUGGESTIONS_NOTE + AUTO_RELEASE_NOTE },
    ])(
        'adds related releases and the instruction to ask the user, auto release $autoRelease',
        async ({ autoRelease, note }) => {
            const { context, request } = contextWith(async () => ({
                feature_flag_id: 42,
                auto_release: autoRelease,
                current: [],
                suggestions: [SUGGESTION],
            }))

            const result = (await createFeatureFlagHooks.afterResponse(context, {}, FLAG)) as Record<string, unknown>

            expect(request).toHaveBeenCalledWith({
                method: 'GET',
                path: '/api/projects/7/releases/flag_suggestions/',
                query: { feature_flag_id: 42 },
                signal: expect.any(AbortSignal),
            })
            expect(result.release_suggestions).toEqual([SUGGESTION])
            expect(result.release_suggestions_note).toBe(note)
            expect((result.filters as { groups: Record<string, unknown>[] }).groups[0]?.condition_id).toBeTruthy()
        }
    )

    it.each([
        {
            name: 'nothing matches',
            request: async () => ({ feature_flag_id: 42, auto_release: true, current: [], suggestions: [] }),
        },
        {
            name: 'the flag is already in a release',
            request: async () => ({
                feature_flag_id: 42,
                auto_release: true,
                current: [{ id: 'release-2', name: 'Checkout' }],
                suggestions: [SUGGESTION],
            }),
        },
        {
            name: 'releases are off for the project',
            request: async () => {
                throw new Error('Releases are not enabled for this project.')
            },
        },
    ])('adds nothing when $name', async ({ request }) => {
        const { context } = contextWith(request)

        const result = (await createFeatureFlagHooks.afterResponse(context, {}, FLAG)) as Record<string, unknown>

        expect(result).not.toHaveProperty('release_suggestions')
        expect(result.key).toBe(FLAG.key)
    })

    it('cancels the lookup and adds nothing when it outlasts the timeout', async () => {
        vi.useFakeTimers()
        let aborted = false
        const { context } = contextWith(
            ({ signal }) =>
                new Promise((_resolve, reject) =>
                    signal?.addEventListener('abort', () => {
                        aborted = true
                        reject(new Error('aborted'))
                    })
                )
        )

        const pending = createFeatureFlagHooks.afterResponse(context, {}, FLAG)
        await vi.advanceTimersByTimeAsync(RELEASE_SUGGESTIONS_TIMEOUT_MS)

        await expect(pending).resolves.not.toHaveProperty('release_suggestions')
        expect(aborted).toBe(true)
    })
})

describe('createFeatureFlagHooks next-step note', () => {
    function launchContext(suggestions: unknown[] = []): Context {
        return contextWith(async () => ({ feature_flag_id: 42, auto_release: false, current: [], suggestions })).context
    }

    afterEach(() => {
        vi.useRealTimers()
        vi.mocked(evaluateFeatureFlags).mockReset().mockResolvedValue({ flags: {}, payloads: {} })
        vi.mocked(resolveFeatureFlagOverrides).mockReset().mockReturnValue({})
        reportExposure.mockReset()
    })

    it.each([
        { name: 'off', flag: { ...FLAG, active: false }, note: OFF_NOTE },
        {
            name: 'an off kill switch',
            flag: { ...FLAG, key: 'disable-checkout-redesign', active: false },
            note: OFF_KILL_SWITCH_NOTE + OFF_CHECK_NOTE + NEXT_STEP_TAIL,
        },
        {
            name: 'on for part of its audience',
            flag: { ...FLAG, active: true, filters: { groups: [{ properties: [], rollout_percentage: 25 }] } },
            note: PARTIAL_ROLLOUT_NOTE + SCHEDULE_TIME_ZONE_NOTE + ON_CHECK_NOTE + NEXT_STEP_TAIL,
        },
        {
            name: 'on for everyone it matches',
            flag: { ...FLAG, active: true },
            note: FULL_ROLLOUT_NOTE + ON_CHECK_NOTE + NEXT_STEP_TAIL,
        },
        {
            name: 'on for part of its audience before a condition that matches everyone',
            flag: {
                ...FLAG,
                active: true,
                filters: {
                    groups: [
                        { properties: [], rollout_percentage: 25 },
                        { properties: [], rollout_percentage: 100 },
                    ],
                },
            },
            note: FULL_ROLLOUT_NOTE + ON_CHECK_NOTE + NEXT_STEP_TAIL,
        },
        {
            name: 'on for part of its audience before a condition that matches everyone, with early exit',
            flag: {
                ...FLAG,
                active: true,
                filters: {
                    early_exit: true,
                    groups: [
                        { properties: [], rollout_percentage: 25 },
                        { properties: [], rollout_percentage: 100 },
                    ],
                },
            },
            note: PARTIAL_ROLLOUT_NOTE + SCHEDULE_TIME_ZONE_NOTE + ON_CHECK_NOTE + NEXT_STEP_TAIL,
        },
        {
            name: 'on with a condition that has no rollout',
            flag: { ...FLAG, active: true, filters: { groups: [{ properties: [], rollout_percentage: null }] } },
            note: FULL_ROLLOUT_NOTE + ON_CHECK_NOTE + NEXT_STEP_TAIL,
        },
        {
            name: 'on at a 0% rollout',
            flag: { ...FLAG, active: true, filters: { groups: [{ properties: [], rollout_percentage: 0 }] } },
            note: NO_AUDIENCE_NOTE + ON_CHECK_NOTE + NEXT_STEP_TAIL,
        },
        {
            name: 'on with no conditions',
            flag: { ...FLAG, active: true, filters: { groups: [] } },
            note: NO_AUDIENCE_NOTE + ON_CHECK_NOTE + NEXT_STEP_TAIL,
        },
        {
            name: 'on and evaluated only on the client',
            flag: { ...FLAG, active: true, evaluation_runtime: 'client' },
            note: FULL_ROLLOUT_NOTE + CLIENT_CHECK_NOTE + NEXT_STEP_TAIL,
        },
        {
            name: 'on for part of its audience and bucketed by device',
            flag: {
                ...FLAG,
                active: true,
                bucketing_identifier: 'device_id',
                filters: { groups: [{ properties: [], rollout_percentage: 25 }] },
            },
            note: PARTIAL_ROLLOUT_NOTE + SCHEDULE_TIME_ZONE_NOTE + DEVICE_CHECK_NOTE + NEXT_STEP_TAIL,
        },
        {
            name: 'off and bucketed by device',
            flag: { ...FLAG, active: false, bucketing_identifier: 'device_id' },
            note: OFF_FLAG_NOTE + SCHEDULE_TIME_ZONE_NOTE + DEVICE_CHECK_NOTE + NEXT_STEP_TAIL,
        },
    ])('adds the next step for a flag that is $name when the launch flag is on', async ({ flag, note }) => {
        launchFlagEvaluatesTo(true)

        const result = (await createFeatureFlagHooks.afterResponse(launchContext(), {}, flag)) as Record<
            string,
            unknown
        >

        expect(result._agentNote).toBe(note)
        expect(evaluateFeatureFlags).toHaveBeenCalledWith([FEATURE_FLAGS_LAUNCH_FLAG], 'user-1', {
            organization: 'org-1',
            project: 'project-1',
        })
    })

    it('checks the launch flag without reporting an exposure', async () => {
        launchFlagEvaluatesTo(true)

        const result = (await createFeatureFlagHooks.afterResponse(launchContext(), {}, FLAG)) as Record<
            string,
            unknown
        >

        expect(result._agentNote).toBe(FULL_ROLLOUT_NOTE + ON_CHECK_NOTE + NEXT_STEP_TAIL)
        expect(reportExposure).not.toHaveBeenCalled()
    })

    it('adds no note when the launch flag is off', async () => {
        const result = (await createFeatureFlagHooks.afterResponse(
            launchContext(),
            {},
            { ...FLAG, active: false }
        )) as Record<string, unknown>

        expect(result).not.toHaveProperty('_agentNote')
    })

    it('returns the created flag with no note when the flag check fails', async () => {
        launchFlagEvaluatesTo(true)
        const context = {
            ...launchContext(),
            getDistinctId: async () => {
                throw new Error('user lookup failed')
            },
        } as unknown as Context

        const result = (await createFeatureFlagHooks.afterResponse(context, {}, FLAG)) as Record<string, unknown>

        expect(result.key).toBe(FLAG.key)
        expect(result).not.toHaveProperty('_agentNote')
    })

    it('adds no note when the flag check outlasts the timeout', async () => {
        vi.useFakeTimers()
        vi.mocked(evaluateFeatureFlags).mockReturnValue(new Promise<FlagEvaluation>(() => {}))

        const pending = createFeatureFlagHooks.afterResponse(launchContext(), {}, { ...FLAG, active: false })
        await vi.advanceTimersByTimeAsync(LAUNCH_FLAG_TIMEOUT_MS)

        const result = (await pending) as Record<string, unknown>
        expect(result.key).toBe(FLAG.key)
        expect(result).not.toHaveProperty('_agentNote')
    })

    it.each([
        { override: true, note: OFF_NOTE },
        { override: false, note: undefined },
    ])('follows a flag override of $override without evaluating the flag', async ({ override, note }) => {
        vi.mocked(resolveFeatureFlagOverrides).mockReturnValue({ [FEATURE_FLAGS_LAUNCH_FLAG]: override })
        launchFlagEvaluatesTo(true)

        const result = (await createFeatureFlagHooks.afterResponse(
            launchContext(),
            {},
            { ...FLAG, active: false }
        )) as Record<string, unknown>

        expect(result._agentNote).toBe(note)
        expect(evaluateFeatureFlags).not.toHaveBeenCalled()
    })

    it('keeps the release suggestions next to the next-step note', async () => {
        launchFlagEvaluatesTo(true)

        const result = (await createFeatureFlagHooks.afterResponse(launchContext([SUGGESTION]), {}, FLAG)) as Record<
            string,
            unknown
        >

        expect(result.release_suggestions).toEqual([SUGGESTION])
        expect(result.release_suggestions_note).toBe(RELEASE_SUGGESTIONS_NOTE)
        expect(result._agentNote).toBe(FULL_ROLLOUT_NOTE + ON_CHECK_NOTE + NEXT_STEP_TAIL)
    })
})

describe('createFeatureFlagHooks batch check', () => {
    const OFF_FLAG = { ...FLAG, active: false }
    const NO_RELEASES = { feature_flag_id: 42, auto_release: false, current: [], suggestions: [] }
    const NOW = Date.parse('2026-12-07T12:00:00Z')
    const MINUTE = 60 * 1000
    let scopes = 0

    function batchContext(earlierCreates: number[]): {
        context: Context
        request: ReturnType<typeof vi.fn>
        cache: MemoryCache<State>
    } {
        const cache = new MemoryCache<State>(`batch-${++scopes}`)
        if (earlierCreates.length > 0) {
            void cache.set('flagBatch:7', { startedAt: Math.min(...earlierCreates), createdAt: earlierCreates })
        }
        const { context, request } = contextWith(async () => NO_RELEASES)
        return { context: { ...context, cache } as Context, request, cache }
    }

    function minutesAgo(...minutes: number[]): number[] {
        return minutes.map((minute) => NOW - minute * MINUTE)
    }

    async function batchNotesForCreatesAt(context: Context, minutes: number[]): Promise<boolean[]> {
        const notes: boolean[] = []
        for (const minute of minutes) {
            vi.setSystemTime(NOW + minute * MINUTE)
            const result = (await createFeatureFlagHooks.afterResponse(context, {}, OFF_FLAG)) as Record<
                string,
                unknown
            >
            notes.push(result._agentNote === `${BATCH_NOTE} ${OFF_NOTE}`)
        }
        return notes
    }

    afterEach(() => {
        vi.useRealTimers()
        vi.mocked(evaluateFeatureFlags).mockReset().mockResolvedValue({ flags: {}, payloads: {} })
    })

    it.each([
        { name: 'the fifth flag in 10 minutes', earlier: minutesAgo(1, 2, 3, 4), batch: true },
        { name: 'a fourth flag in 10 minutes', earlier: minutesAgo(1, 2, 3), batch: false },
        { name: 'a fifth flag when one is older than 10 minutes', earlier: minutesAgo(1, 2, 3, 11), batch: false },
    ])('$name: batch note $batch', async ({ earlier, batch }) => {
        vi.useFakeTimers({ now: NOW, toFake: ['Date'] })
        launchFlagEvaluatesTo(true)
        const { context, request } = batchContext(earlier)

        const result = (await createFeatureFlagHooks.afterResponse(context, {}, OFF_FLAG)) as Record<string, unknown>

        expect(result._agentNote).toBe(batch ? `${BATCH_NOTE} ${OFF_NOTE}` : OFF_NOTE)
        expect(request.mock.calls.map(([opts]) => (opts as { path: string }).path)).toEqual([
            '/api/projects/7/releases/flag_suggestions/',
        ])
    })

    it('shows the note once while creates keep coming two minutes apart', async () => {
        vi.useFakeTimers({ now: NOW, toFake: ['Date'] })
        launchFlagEvaluatesTo(true)
        const { context } = batchContext([])

        const notes = await batchNotesForCreatesAt(context, [0, 2, 4, 6, 8, 10, 12, 14])

        expect(notes).toEqual([false, false, false, false, true, false, false, false])
    })

    it('shows the note again for a batch that starts after 10 minutes without creates', async () => {
        vi.useFakeTimers({ now: NOW, toFake: ['Date'] })
        launchFlagEvaluatesTo(true)
        const { context } = batchContext([])

        const notes = await batchNotesForCreatesAt(context, [0, 1, 2, 3, 4, 14, 15, 16, 17, 18])

        expect(notes).toEqual([false, false, false, false, true, false, false, false, false, true])
    })

    it('drops the last batch marker when a new batch starts', async () => {
        vi.useFakeTimers({ now: NOW, toFake: ['Date'] })
        launchFlagEvaluatesTo(true)
        const { context, cache } = batchContext([])
        const firstBatch = `flagBatchNoted:7:${NOW}` as `flagBatchNoted:${string}`

        await batchNotesForCreatesAt(context, [0, 1, 2, 3, 4])
        expect(await cache.get(firstBatch)).toEqual(expect.any(Number))

        await batchNotesForCreatesAt(context, [14])
        expect(await cache.get(firstBatch)).toBeUndefined()
    })

    it('counts a zero-padded project ID as the same project', async () => {
        vi.useFakeTimers({ now: NOW, toFake: ['Date'] })
        launchFlagEvaluatesTo(true)
        const { context } = batchContext(minutesAgo(1, 2, 3, 4))
        const padded = {
            ...context,
            stateManager: { ...context.stateManager, getProjectId: async () => '007' },
        } as unknown as Context

        const result = (await createFeatureFlagHooks.afterResponse(padded, {}, OFF_FLAG)) as Record<string, unknown>

        expect(result._agentNote).toBe(`${BATCH_NOTE} ${OFF_NOTE}`)
    })

    it('shows the note once when two creates reach the batch size together', async () => {
        vi.useFakeTimers({ now: NOW, toFake: ['Date'] })
        launchFlagEvaluatesTo(true)
        const { context } = batchContext(minutesAgo(1, 2, 3, 4))

        const results = (await Promise.all([
            createFeatureFlagHooks.afterResponse(context, {}, OFF_FLAG),
            createFeatureFlagHooks.afterResponse(context, {}, OFF_FLAG),
        ])) as Record<string, unknown>[]

        expect(results.map((result) => result._agentNote).sort()).toEqual(
            [`${BATCH_NOTE} ${OFF_NOTE}`, OFF_NOTE].sort()
        )
    })

    it('keeps only the creates inside the window, plus this one', async () => {
        vi.useFakeTimers({ now: NOW, toFake: ['Date'] })
        launchFlagEvaluatesTo(true)
        const { context, cache } = batchContext(minutesAgo(12, 2))

        await createFeatureFlagHooks.afterResponse(context, {}, OFF_FLAG)

        expect(await cache.get('flagBatch:7')).toEqual({
            startedAt: NOW - 12 * MINUTE,
            createdAt: [NOW - 2 * MINUTE, NOW],
        })
    })

    it('keeps only the newest five creates', async () => {
        vi.useFakeTimers({ now: NOW, toFake: ['Date'] })
        launchFlagEvaluatesTo(true)
        const { context, cache } = batchContext(minutesAgo(5, 4, 3, 2, 1))

        await createFeatureFlagHooks.afterResponse(context, {}, OFF_FLAG)

        expect(await cache.get('flagBatch:7')).toEqual({
            startedAt: NOW - 5 * MINUTE,
            createdAt: [...minutesAgo(4, 3, 2, 1), NOW],
        })
    })

    it('adds no batch note when the cache fails', async () => {
        launchFlagEvaluatesTo(true)
        const { context } = batchContext([])
        const failing = {
            ...context,
            cache: { get: async () => Promise.reject(new Error('Redis down')), set: async () => undefined },
        } as unknown as Context

        const result = (await createFeatureFlagHooks.afterResponse(failing, {}, OFF_FLAG)) as Record<string, unknown>

        expect(result._agentNote).toBe(OFF_NOTE)
    })

    it('does not count creates while the launch flag is off', async () => {
        const { context, cache } = batchContext(minutesAgo(1, 2, 3, 4))

        await createFeatureFlagHooks.afterResponse(context, {}, OFF_FLAG)

        expect((await cache.get('flagBatch:7'))?.createdAt).toHaveLength(4)
    })
})
