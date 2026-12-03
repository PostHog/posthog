import { afterEach, describe, expect, it, vi } from 'vitest'

import { isFeatureFlagEnabled, resolveFeatureFlagOverrides } from '@/lib/posthog/flags'
import createFeatureFlagHooks, {
    AUTO_RELEASE_NOTE,
    BATCH_NOTE,
    BATCH_SIZE,
    FULL_ROLLOUT_NOTE,
    NEXT_STEP_TAIL,
    OFF_FLAG_NOTE,
    PARTIAL_ROLLOUT_NOTE,
    RELEASE_SUGGESTIONS_NOTE,
    RELEASE_SUGGESTIONS_TIMEOUT_MS,
} from '@/tools/featureFlags/createFeatureFlagHooks'
import { FEATURE_FLAGS_LAUNCH_FLAG } from '@/tools/featureFlags/launchFlag'
import type { Context } from '@/tools/types'

vi.mock('@/lib/posthog/flags', () => ({
    isFeatureFlagEnabled: vi.fn(async () => false),
    resolveFeatureFlagOverrides: vi.fn(() => ({})),
}))

const FLAG = { id: 42, key: 'checkout-redesign', filters: { groups: [{ properties: [], rollout_percentage: 100 }] } }
const SUGGESTION = { id: 'release-1', name: 'Checkout redesign', matched_terms: ['checkout', 'redesign'] }

function contextWith(request: (opts: { signal?: AbortSignal }) => Promise<unknown>): {
    context: Context
    request: ReturnType<typeof vi.fn>
} {
    const requestMock = vi.fn(request)
    const context = {
        stateManager: { getProjectId: async () => '7' },
        api: { request: requestMock },
    } as unknown as Context
    return { context, request: requestMock }
}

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
    function launchContext(): Context {
        return {
            stateManager: {
                getProjectId: async () => '7',
                getAnalyticsContext: async () => ({ organizationId: 'org-1', projectUuid: 'project-1' }),
            },
            getDistinctId: async () => 'user-1',
            api: { request: async () => ({ feature_flag_id: 42, auto_release: false, current: [], suggestions: [] }) },
        } as unknown as Context
    }

    afterEach(() => {
        vi.mocked(isFeatureFlagEnabled).mockReset().mockResolvedValue(false)
        vi.mocked(resolveFeatureFlagOverrides).mockReset().mockReturnValue({})
    })

    it.each([
        { name: 'off', flag: { ...FLAG, active: false }, note: OFF_FLAG_NOTE },
        {
            name: 'on for part of its audience',
            flag: { ...FLAG, active: true, filters: { groups: [{ properties: [], rollout_percentage: 25 }] } },
            note: PARTIAL_ROLLOUT_NOTE,
        },
        { name: 'on for everyone it matches', flag: { ...FLAG, active: true }, note: FULL_ROLLOUT_NOTE },
        {
            name: 'on with a condition that has no rollout',
            flag: { ...FLAG, active: true, filters: { groups: [{ properties: [], rollout_percentage: null }] } },
            note: FULL_ROLLOUT_NOTE,
        },
    ])('adds the next step for a flag that is $name when the launch flag is on', async ({ flag, note }) => {
        vi.mocked(isFeatureFlagEnabled).mockResolvedValue(true)

        const result = (await createFeatureFlagHooks.afterResponse(launchContext(), {}, flag)) as Record<
            string,
            unknown
        >

        expect(result._agentNote).toBe(note + NEXT_STEP_TAIL)
        expect(isFeatureFlagEnabled).toHaveBeenCalledWith(FEATURE_FLAGS_LAUNCH_FLAG, 'user-1', {
            organization: 'org-1',
            project: 'project-1',
        })
    })

    it('adds no note when the launch flag is off', async () => {
        const result = (await createFeatureFlagHooks.afterResponse(
            launchContext(),
            {},
            { ...FLAG, active: false }
        )) as Record<string, unknown>

        expect(result).not.toHaveProperty('_agentNote')
    })

    it('follows a flag override without evaluating the flag', async () => {
        vi.mocked(resolveFeatureFlagOverrides).mockReturnValue({ [FEATURE_FLAGS_LAUNCH_FLAG]: true })

        const result = (await createFeatureFlagHooks.afterResponse(
            launchContext(),
            {},
            { ...FLAG, active: false }
        )) as Record<string, unknown>

        expect(result._agentNote).toBe(OFF_FLAG_NOTE + NEXT_STEP_TAIL)
        expect(isFeatureFlagEnabled).not.toHaveBeenCalled()
    })
})

describe('createFeatureFlagHooks batch check', () => {
    const BATCH_FLAG = { ...FLAG, active: false, created_by: { id: 5 } }

    function minutesAgo(minutes: number): string {
        return new Date(Date.now() - minutes * 60 * 1000).toISOString()
    }

    function batchContext(createdAt: string[]): { context: Context; request: ReturnType<typeof vi.fn> } {
        const request = vi.fn(async (opts: { path: string }) =>
            opts.path.includes('/releases/')
                ? { feature_flag_id: 42, auto_release: false, current: [], suggestions: [] }
                : { results: createdAt.map((created_at) => ({ created_at })) }
        )
        const context = {
            stateManager: {
                getProjectId: async () => '7',
                getAnalyticsContext: async () => ({ organizationId: 'org-1', projectUuid: 'project-1' }),
            },
            getDistinctId: async () => 'user-1',
            api: { request },
        } as unknown as Context
        return { context, request }
    }

    afterEach(() => {
        vi.mocked(isFeatureFlagEnabled).mockReset().mockResolvedValue(false)
    })

    it.each([
        { name: 'five flags in the last 10 minutes', minutes: [0, 1, 2, 3, 9], batch: true },
        { name: 'five flags with the oldest 11 minutes ago', minutes: [0, 1, 2, 3, 11], batch: false },
        { name: 'four flags in the last 10 minutes', minutes: [0, 1, 2, 3], batch: false },
    ])('notes a batch only for $name', async ({ minutes, batch }) => {
        vi.mocked(isFeatureFlagEnabled).mockResolvedValue(true)
        const { context, request } = batchContext(minutes.map(minutesAgo))

        const result = (await createFeatureFlagHooks.afterResponse(context, {}, BATCH_FLAG)) as Record<string, unknown>

        const note = OFF_FLAG_NOTE + NEXT_STEP_TAIL
        expect(result._agentNote).toBe(batch ? `${BATCH_NOTE} ${note}` : note)
        expect(request).toHaveBeenCalledWith({
            method: 'GET',
            path: '/api/projects/7/feature_flags/',
            query: { created_by_id: 5, order: '-created_at', limit: BATCH_SIZE },
            signal: expect.any(AbortSignal),
        })
    })

    it('skips the batch lookup when the launch flag is off', async () => {
        const { context, request } = batchContext([0, 1, 2, 3, 4].map(minutesAgo))

        await createFeatureFlagHooks.afterResponse(context, {}, BATCH_FLAG)

        expect(request.mock.calls.map(([opts]) => (opts as { path: string }).path)).toEqual([
            '/api/projects/7/releases/flag_suggestions/',
        ])
    })

    it('skips the batch lookup when the response names no creator', async () => {
        vi.mocked(isFeatureFlagEnabled).mockResolvedValue(true)
        const { context, request } = batchContext([0, 1, 2, 3, 4].map(minutesAgo))

        const result = (await createFeatureFlagHooks.afterResponse(context, {}, { ...FLAG, active: false })) as Record<
            string,
            unknown
        >

        expect(result._agentNote).toBe(OFF_FLAG_NOTE + NEXT_STEP_TAIL)
        expect(request.mock.calls.map(([opts]) => (opts as { path: string }).path)).toEqual([
            '/api/projects/7/releases/flag_suggestions/',
        ])
    })
})
