import { MOCK_DEFAULT_TEAM } from '~/lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { connect, kea, listeners } from 'kea'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'
import { createElement } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    type PaginatedSpaceListApi,
    type SpaceApi,
    type SpaceSetupStatusApi,
    SpaceSetupStatusEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { SPACES_EVENTS } from './spacesAnalytics'
import { SpacesList } from './SpacesList'
import { SETUP_POLL_INTERVAL_MS, spacesListLogic } from './spacesListLogic'

const SPACE_UUID_1 = '11111111-1111-4111-8111-111111111111'
const SPACE_UUID_2 = '22222222-2222-4222-8222-222222222222'
const SPACE_UUID_3 = '33333333-3333-4333-8333-333333333333'
const COLLECTION_UUID_1 = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
const COLLECTION_UUID_2 = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
const RUN_UUID = '99999999-9999-4999-8999-999999999999'

const BOTH_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

function makeSpace(overrides: Partial<SpaceApi> = {}): SpaceApi {
    return {
        id: SPACE_UUID_1,
        name: 'Checkout',
        description: 'Cart, payment form, and receipt emails.\nKeep conversion high.',
        collection_id: COLLECTION_UUID_1,
        collection_path: 'Checkout',
        context_notebook_short_id: 'nb-1',
        goals: [],
        counts: { open_reports: 3, scouts: 2, open_specs: 1 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
        ...overrides,
    }
}

function createDeferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (error: unknown) => void } {
    let resolve!: (value: T) => void
    let reject!: (error: unknown) => void
    const promise = new Promise<T>((res, rej) => {
        resolve = res
        reject = rej
    })
    return { promise, resolve, reject }
}

describe('spacesListLogic', () => {
    let logic: ReturnType<typeof spacesListLogic.build> | null = null

    beforeEach(() => {
        initKeaTests()
        featureFlagLogic.mount()
    })

    afterEach(() => {
        cleanup()
        jest.useRealTimers()
        jest.restoreAllMocks()
        logic?.unmount()
        logic = null
    })

    it.each([
        [
            'self-driving-spaces is off',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
            },
        ],
        [
            'self-driving-quill-ui is off',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'control',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
            },
        ],
    ])('sends no spaces request on mount when %s', async (_label, flags) => {
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => {
                    requests += 1
                    return [200, { count: 0, next: null, previous: null, results: [] }]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => {
                    requests += 1
                    return [200, { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null }]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], flags)

        logic = spacesListLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests).toBe(0)
        expect(logic.values.spaces).toEqual([])
    })

    it('loads all pages of spaces and preserves the server count', async () => {
        const space1 = makeSpace({ id: SPACE_UUID_1, name: 'Checkout', collection_id: COLLECTION_UUID_1 })
        const space2 = makeSpace({ id: SPACE_UUID_2, name: 'Mobile app', collection_id: COLLECTION_UUID_2 })
        const requestedOffsets: Array<string | null> = []

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': ({ request }) => {
                    const url = new URL(request.url)
                    const offset = url.searchParams.get('offset')
                    requestedOffsets.push(offset)
                    if (!offset) {
                        const page1: PaginatedSpaceListApi = {
                            count: 101,
                            next: 'http://localhost/api/projects/997/signals/spaces/?limit=100&offset=100',
                            previous: null,
                            results: [space1],
                        }
                        return [200, page1]
                    }
                    const page2: PaginatedSpaceListApi = {
                        count: 101,
                        next: null,
                        previous: 'http://localhost/api/projects/997/signals/spaces/?limit=100',
                        results: [space2],
                    }
                    return [200, page2]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

        expect(requestedOffsets).toEqual([null, '100'])
        expect(logic.values.spaces).toEqual([space1, space2])
        expect(logic.values.spacesCount).toBe(101)
        expect(logic.values.spacesLoaded).toBe(true)
        expect(logic.values.spacesUnavailable).toBe(false)
    })

    it('stays in loading state when team id is not known yet, then loads once the team arrives', async () => {
        const space = makeSpace()
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => {
                    requests += 1
                    return [200, { count: 1, next: null, previous: null, results: [space] }]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        teamLogic.actions.loadCurrentTeamSuccess(null)
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests).toBe(0)
        expect(logic.values.spacesLoading).toBe(true)
        expect(logic.values.spacesLoaded).toBe(false)

        teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
        await expectLogic(logic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

        expect(requests).toBe(1)
        expect(logic.values.spacesLoading).toBe(false)
        expect(logic.values.spaces).toEqual([space])
    })

    it('does not let a stale list response undo a rename committed via upsertSpace', async () => {
        const oldSpace = makeSpace({ id: SPACE_UUID_1, name: 'Checkout' })
        const renamedSpace = makeSpace({ id: SPACE_UUID_1, name: 'Billing & Checkout' })
        const otherSpace = makeSpace({ id: SPACE_UUID_2, name: 'Website', collection_id: COLLECTION_UUID_2 })
        const deferred = createDeferred<PaginatedSpaceListApi>()

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': async () => {
                    const response = await deferred.promise
                    return [200, response]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()

        logic.actions.upsertSpace(renamedSpace)
        deferred.resolve({ count: 2, next: null, previous: null, results: [oldSpace, otherSpace] })

        await expectLogic(logic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

        expect(logic.values.spaces.find((s) => s.id === SPACE_UUID_1)?.name).toBe('Billing & Checkout')
        expect(logic.values.spaces.find((s) => s.id === SPACE_UUID_2)?.name).toBe('Website')
    })

    it('sets spacesUnavailable when the list request fails without firing the global loader toast', async () => {
        const toastSpy = jest.spyOn(lemonToast, 'error').mockReturnValue('')
        try {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/': () => [500, { detail: 'Server error' }],
                    '/api/projects/:team_id/signals/spaces/setup/': () => [
                        200,
                        { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                    ],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            logic = spacesListLogic()
            logic.mount()

            await expectLogic(logic).toDispatchActions(['loadSpacesFailure']).toFinishAllListeners()

            expect(logic.values.spaces).toEqual([])
            expect(logic.values.spacesUnavailable).toBe(true)
            expect(logic.values.spacesLoading).toBe(false)
            expect(toastSpy).not.toHaveBeenCalled()
        } finally {
            toastSpy.mockRestore()
        }
    })

    it.each([
        [
            'the current team becomes unknown',
            () => {
                teamLogic.actions.loadCurrentTeamSuccess(null)
            },
        ],
        [
            'self-driving-spaces turns off',
            () => {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...BOTH_FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                })
            },
        ],
    ])('stops paginating spaces without entering an error state when %s', async (_label, invalidate) => {
        const page1Deferred = createDeferred<PaginatedSpaceListApi>()
        const requestedOffsets: Array<string | null> = []

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': async ({ request }) => {
                    const offset = new URL(request.url).searchParams.get('offset')
                    requestedOffsets.push(offset)
                    if (!offset) {
                        return [200, await page1Deferred.promise]
                    }
                    return [200, { count: 2, next: null, previous: null, results: [makeSpace({ id: SPACE_UUID_2 })] }]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()

        invalidate()
        page1Deferred.resolve({
            count: 2,
            next: 'http://localhost/api/projects/997/signals/spaces/?limit=1&offset=1',
            previous: null,
            results: [makeSpace({ id: SPACE_UUID_1 })],
        })
        await expectLogic(logic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

        expect(requestedOffsets).toEqual([null])
        expect(logic.values.spacesUnavailable).toBe(false)
        expect(logic.values.spacesResponse).toBeNull()
    })

    it('drops a superseded loadSpaces rejection without replacing fresh spaces with an error', async () => {
        const staleFirstPage = createDeferred<[number, Record<string, any>]>()
        const freshSpace = makeSpace({ id: SPACE_UUID_2, name: 'Fresh space' })
        let calls = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => {
                    calls += 1
                    if (calls === 1) {
                        return staleFirstPage.promise
                    }
                    return [200, { count: 1, next: null, previous: null, results: [freshSpace] }]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()
        logic.actions.loadSpaces()
        await expectLogic(logic).toDispatchActions(['loadSpacesSuccess'])

        expect(logic.values.spaces).toEqual([freshSpace])
        expect(logic.values.spacesUnavailable).toBe(false)

        staleFirstPage.resolve([500, { detail: 'Stale error' }])
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.spaces).toEqual([freshSpace])
        expect(logic.values.spacesUnavailable).toBe(false)
    })

    it('restarts the list load for a new team when the team changes mid-request and never shows No spaces yet for an unread list', async () => {
        const teamADeferred = createDeferred<PaginatedSpaceListApi>()
        const teamBDeferred = createDeferred<PaginatedSpaceListApi>()
        const teamASpace = makeSpace({ id: SPACE_UUID_1, name: 'Team A space' })
        const teamBSpace = makeSpace({ id: SPACE_UUID_2, name: 'Team B space', collection_id: COLLECTION_UUID_2 })
        const requestedTeams: string[] = []
        const teamBId = MOCK_DEFAULT_TEAM.id + 1

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': async ({ params }) => {
                    const teamId = String(params.team_id)
                    requestedTeams.push(teamId)
                    if (teamId === String(MOCK_DEFAULT_TEAM.id)) {
                        return [200, await teamADeferred.promise]
                    }
                    return [200, await teamBDeferred.promise]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        render(createElement(SpacesList))
        logic = spacesListLogic()
        await waitFor(() => {
            expect(requestedTeams).toEqual([String(MOCK_DEFAULT_TEAM.id)])
        })
        expect(screen.queryByText('No spaces yet')).toBeNull()

        // Switch teams while Team A's list request is still pending.
        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: teamBId })
        teamADeferred.resolve({ count: 1, next: null, previous: null, results: [teamASpace] })
        await waitFor(() => {
            expect(requestedTeams).toEqual([String(MOCK_DEFAULT_TEAM.id), String(teamBId)])
        })
        expect(logic.values.spacesLoaded).toBe(false)
        expect(screen.queryByText('No spaces yet')).toBeNull()

        teamBDeferred.resolve({ count: 1, next: null, previous: null, results: [teamBSpace] })
        await expectLogic(logic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

        expect(logic.values.spaces).toEqual([teamBSpace])
        expect(screen.getByText('Team B space')).toBeTruthy()
    })

    it.each<['empty' | 'nonempty', 'success' | 'error']>([
        ['empty', 'success'],
        ['nonempty', 'error'],
    ])(
        'clears a settled %s team list when switching teams so the new team stays loading until its %s read answers',
        async (initialKind, nextOutcome) => {
            const teamBDeferred = createDeferred<[number, PaginatedSpaceListApi | Record<string, string>]>()
            const teamASpace = makeSpace({ id: SPACE_UUID_1, name: 'Team A space' })
            const teamBSpace = makeSpace({ id: SPACE_UUID_2, name: 'Team B space', collection_id: COLLECTION_UUID_2 })
            const teamBId = MOCK_DEFAULT_TEAM.id + 1

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/': async ({ params }) => {
                        if (String(params.team_id) === String(MOCK_DEFAULT_TEAM.id)) {
                            const results = initialKind === 'empty' ? [] : [teamASpace]
                            return [200, { count: results.length, next: null, previous: null, results }]
                        }
                        return await teamBDeferred.promise
                    },
                    '/api/projects/:team_id/signals/spaces/setup/': () => [
                        200,
                        { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                    ],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            render(createElement(SpacesList))
            logic = spacesListLogic()
            await expectLogic(logic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

            if (initialKind === 'empty') {
                expect(screen.getByText('No spaces yet')).toBeTruthy()
            } else {
                expect(screen.getByText('Team A space')).toBeTruthy()
            }

            teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: teamBId })

            expect(logic.values.spacesResponse).toBeNull()
            expect(logic.values.spacesLoaded).toBe(false)
            expect(logic.values.spacesLoading).toBe(true)
            await waitFor(() => {
                expect(screen.queryByText('No spaces yet')).toBeNull()
                expect(screen.queryByText('Team A space')).toBeNull()
            })

            if (nextOutcome === 'success') {
                teamBDeferred.resolve([200, { count: 1, next: null, previous: null, results: [teamBSpace] }])
                await expectLogic(logic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()
                expect(logic.values.spaces).toEqual([teamBSpace])
                expect(screen.getByText('Team B space')).toBeTruthy()
            } else {
                teamBDeferred.resolve([500, { detail: 'Server error' }])
                await expectLogic(logic).toDispatchActions(['loadSpacesFailure']).toFinishAllListeners()
                expect(logic.values.spaces).toEqual([])
                expect(logic.values.spacesUnavailable).toBe(true)
                expect(screen.queryByText('Team A space')).toBeNull()
                expect(screen.getByText('Spaces didn’t load')).toBeTruthy()
            }
        }
    )

    it('captures the list-viewed event only once the list is visible, not when a hidden list loads', async () => {
        const captureSpy = jest.spyOn(posthog, 'capture')
        const space = makeSpace()
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 12, next: null, previous: null, results: [space] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

        expect(captureSpy).not.toHaveBeenCalledWith(SPACES_EVENTS.LIST_VIEWED, expect.anything())

        logic.actions.setListVisible(true)
        await expectLogic(logic).toFinishAllListeners()

        expect(captureSpy).toHaveBeenCalledWith(SPACES_EVENTS.LIST_VIEWED, {
            inbox_client: expect.any(String),
            space_count: 12,
        })
    })

    it('treats a 501 from initial GET spaces/setup/ as none silently', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    501,
                    { code: 'not_implemented', detail: 'Not implemented yet.' },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpacesSuccess', 'setupStatusReceived']).toFinishAllListeners()

        expect(logic.values.setupStatus?.status).toBe(SpaceSetupStatusEnumApi.None)
        expect(logic.values.isSetupRunning).toBe(false)
        expect(logic.values.setupError).toBeNull()
    })

    it.each<[string, SpaceSetupStatusApi, boolean, string | null, string | null]>([
        [
            'done with space_id',
            { status: SpaceSetupStatusEnumApi.Done, run_id: RUN_UUID, space_id: SPACE_UUID_3 },
            false,
            SPACE_UUID_3,
            null,
        ],
        [
            'failed',
            { status: SpaceSetupStatusEnumApi.Failed, run_id: RUN_UUID, space_id: null },
            false,
            null,
            'Space setup could not finish. Try again or create a space yourself.',
        ],
    ])(
        'resumes %s setup state on mount',
        async (_label, initialStatus, expectedRunning, expectedSpaceId, expectedError) => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/': () => [
                        200,
                        { count: 0, next: null, previous: null, results: [] },
                    ],
                    '/api/projects/:team_id/signals/spaces/setup/': () => [200, initialStatus],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            logic = spacesListLogic()
            logic.mount()
            await expectLogic(logic).toDispatchActions(['setupStatusReceived']).toFinishAllListeners()

            expect(logic.values.isSetupRunning).toBe(expectedRunning)
            expect(logic.values.setupStatus?.space_id ?? null).toBe(expectedSpaceId)
            expect(logic.values.setupError).toBe(expectedError)
        }
    )

    it('resumes a running setup on mount and polls until done', async () => {
        jest.useFakeTimers()
        const createdSpace = makeSpace({ id: SPACE_UUID_3, name: 'Website' })
        let pollCalls = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    pollCalls < 2
                        ? { count: 0, next: null, previous: null, results: [] }
                        : { count: 1, next: null, previous: null, results: [createdSpace] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => {
                    pollCalls += 1
                    return [
                        200,
                        pollCalls === 1
                            ? { status: SpaceSetupStatusEnumApi.Running, run_id: RUN_UUID, space_id: null }
                            : { status: SpaceSetupStatusEnumApi.Done, run_id: RUN_UUID, space_id: createdSpace.id },
                    ]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()
        await jest.advanceTimersByTimeAsync(0)
        expect(logic.values.isSetupRunning).toBe(true)

        await jest.advanceTimersByTimeAsync(SETUP_POLL_INTERVAL_MS)

        expect(logic.values.isSetupRunning).toBe(false)
        expect(logic.values.setupStatus?.space_id).toBe(createdSpace.id)
        expect(logic.values.spaces).toEqual([createdSpace])
    })

    it('surfaces a plain error when POST spaces/setup/ returns 501', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    501,
                    { code: 'not_implemented', detail: 'This part of spaces is not available yet.' },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    501,
                    {
                        type: 'server_error',
                        code: 'not_implemented',
                        detail: 'This part of spaces is not available yet.',
                        attr: null,
                    },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpacesSuccess', 'setupStatusReceived'])

        logic.actions.startFirstSpaceSetup()
        await expectLogic(logic).toDispatchActions(['setupFailed']).toFinishAllListeners()

        expect(logic.values.setupStarting).toBe(false)
        expect(logic.values.isSetupRunning).toBe(false)
        expect(logic.values.setupError).toBe('This part of spaces is not available yet.')
    })

    it('sends a retry started in a microtask from a setupFailed listener', async () => {
        const firstAttempt = createDeferred<[number, Record<string, any>]>()
        let postCalls = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/setup/': () => {
                    postCalls += 1
                    if (postCalls === 1) {
                        return firstAttempt.promise
                    }
                    return [200, { status: SpaceSetupStatusEnumApi.Done, run_id: RUN_UUID, space_id: SPACE_UUID_3 }]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        let retried = false
        const retryOnFailureLogic = kea([
            connect(() => ({
                actions: [spacesListLogic, ['setupFailed', 'startFirstSpaceSetup']],
            })),
            listeners(({ actions }) => ({
                setupFailed: () => {
                    if (retried) {
                        return
                    }
                    retried = true
                    queueMicrotask(() => {
                        actions.startFirstSpaceSetup()
                    })
                },
            })),
        ])

        logic = spacesListLogic()
        logic.mount()
        const mountedRetryLogic = retryOnFailureLogic()
        mountedRetryLogic.mount()
        try {
            await expectLogic(logic).toFinishAllListeners()

            logic.actions.startFirstSpaceSetup()
            expect(logic.values.setupStarting).toBe(true)

            firstAttempt.resolve([500, { detail: 'Temporary error' }])
            await expectLogic(logic).toDispatchActions(['setupFailed', 'startFirstSpaceSetup']).toFinishAllListeners()

            expect(postCalls).toBe(2)
            expect(logic.values.setupStarting).toBe(false)
            expect(logic.values.setupError).toBeNull()
            expect(logic.values.setupStatus?.status).toBe(SpaceSetupStatusEnumApi.Done)
        } finally {
            mountedRetryLogic.unmount()
        }
    })

    it('ends the running state and shows a recoverable error when a setup poll fails', async () => {
        jest.useFakeTimers()
        let getCalls = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => {
                    getCalls += 1
                    if (getCalls === 1) {
                        return [200, { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null }]
                    }
                    return [500, { detail: 'Setup status check failed.' }]
                },
            },
            post: {
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.Running, run_id: RUN_UUID, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()
        await jest.advanceTimersByTimeAsync(0)

        logic.actions.startFirstSpaceSetup()
        await jest.advanceTimersByTimeAsync(0)
        expect(logic.values.isSetupRunning).toBe(true)

        await jest.advanceTimersByTimeAsync(SETUP_POLL_INTERVAL_MS)

        expect(logic.values.isSetupRunning).toBe(false)
        expect(logic.values.setupStarting).toBe(false)
        expect(logic.values.setupStatus).toBeNull()
        expect(logic.values.setupError).toBe('Setup status check failed.')

        const callsAfterFailure = getCalls
        await jest.advanceTimersByTimeAsync(SETUP_POLL_INTERVAL_MS * 3)
        expect(getCalls).toBe(callsAfterFailure)
    })

    it('keeps only one setup-status request in flight at a time and ignores responses arriving after a terminal state', async () => {
        jest.useFakeTimers()
        const slowPoll = createDeferred<SpaceSetupStatusApi>()
        let getCalls = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': async () => {
                    getCalls += 1
                    if (getCalls === 1) {
                        return [200, { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null }]
                    }
                    const status = await slowPoll.promise
                    return [200, status]
                },
            },
            post: {
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.Running, run_id: RUN_UUID, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()
        await jest.advanceTimersByTimeAsync(0)

        logic.actions.startFirstSpaceSetup()
        await jest.advanceTimersByTimeAsync(0)

        // First poll starts and stays in flight beyond multiple poll intervals.
        await jest.advanceTimersByTimeAsync(SETUP_POLL_INTERVAL_MS)
        expect(getCalls).toBe(2)

        await jest.advanceTimersByTimeAsync(SETUP_POLL_INTERVAL_MS * 3)
        logic.actions.pollSetupStatus()
        await jest.advanceTimersByTimeAsync(0)
        expect(getCalls).toBe(2)

        // A terminal state lands before the slow poll resolves; the late "running" response must be ignored.
        logic.actions.setupStatusReceived({
            status: SpaceSetupStatusEnumApi.Done,
            run_id: RUN_UUID,
            space_id: SPACE_UUID_3,
        })
        expect(logic.values.isSetupRunning).toBe(false)
        expect(logic.values.setupStatus?.space_id).toBe(SPACE_UUID_3)

        slowPoll.resolve({ status: SpaceSetupStatusEnumApi.Running, run_id: RUN_UUID, space_id: null })
        await jest.advanceTimersByTimeAsync(0)

        expect(logic.values.setupStatus?.status).toBe(SpaceSetupStatusEnumApi.Done)
        expect(logic.values.setupStatus?.space_id).toBe(SPACE_UUID_3)
        expect(logic.values.isSetupRunning).toBe(false)

        await jest.advanceTimersByTimeAsync(SETUP_POLL_INTERVAL_MS * 2)
        expect(getCalls).toBe(2)
    })

    it('polls GET spaces/setup/ while running and reloads spaces when done', async () => {
        jest.useFakeTimers()
        const createdSpace = makeSpace({ id: SPACE_UUID_3, name: 'Website' })
        let listCalls = 0
        let pollCalls = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => {
                    listCalls += 1
                    return [
                        200,
                        listCalls === 1
                            ? { count: 0, next: null, previous: null, results: [] }
                            : { count: 1, next: null, previous: null, results: [createdSpace] },
                    ]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => {
                    pollCalls += 1
                    if (pollCalls === 1) {
                        return [200, { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null }]
                    }
                    return [
                        200,
                        pollCalls === 2
                            ? { status: SpaceSetupStatusEnumApi.Running, run_id: RUN_UUID, space_id: null }
                            : { status: SpaceSetupStatusEnumApi.Done, run_id: RUN_UUID, space_id: createdSpace.id },
                    ]
                },
            },
            post: {
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.Running, run_id: RUN_UUID, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spacesListLogic()
        logic.mount()
        await jest.advanceTimersByTimeAsync(0)

        logic.actions.startFirstSpaceSetup()
        await jest.advanceTimersByTimeAsync(0)
        expect(logic.values.isSetupRunning).toBe(true)

        await jest.advanceTimersByTimeAsync(SETUP_POLL_INTERVAL_MS)
        expect(logic.values.isSetupRunning).toBe(true)

        await jest.advanceTimersByTimeAsync(SETUP_POLL_INTERVAL_MS)

        expect(logic.values.isSetupRunning).toBe(false)
        expect(logic.values.setupStatus?.space_id).toBe(createdSpace.id)
        expect(logic.values.spaces).toEqual([createdSpace])
    })
})
