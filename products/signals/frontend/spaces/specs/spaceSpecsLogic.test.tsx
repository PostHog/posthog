import { MOCK_DEFAULT_TEAM } from '~/lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { cleanup, render, waitFor } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { toast } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { writeToClipboard } from 'lib/utils/writeToClipboard'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    type PaginatedSpaceSpecListApi,
    type PatchedSpaceSpecUpdateApi,
    SignalReportStatusEnumApi,
    SignalSpaceSpecStateEnumApi,
    type SpaceApi,
    SpaceSetupStatusEnumApi,
    type SpaceSpecApi,
    type SpaceSpecCreateApi,
    type SpaceSpecDetailApi,
    SpaceSpecProposerKindEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { spaceOverviewLogic } from '../overview/spaceOverviewLogic'
import { isSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import { spaceLogic } from '../spaceLogic'
import { spacesListLogic } from '../spacesListLogic'
import { inboxSpaceSpecUrl, inboxSpaceUrl } from '../spaceUrls'
import { SPACE_SPECS_EVENTS } from './spaceSpecsAnalytics'
import { spaceSpecsLogic } from './spaceSpecsLogic'
import { SpaceSpecsTab } from './SpaceSpecsTab'

jest.mock('lib/utils/writeToClipboard', () => ({
    writeToClipboard: jest.fn().mockResolvedValue('copied'),
}))

jest.mock('@posthog/quill', () => {
    const actual = jest.requireActual('@posthog/quill')
    return {
        ...actual,
        toast: {
            success: jest.fn(),
            error: jest.fn(),
            info: jest.fn(),
            warning: jest.fn(),
        },
    }
})

const SPACE_UUID = '11111111-1111-4111-8111-111111111111'
const OTHER_SPACE_UUID = '33333333-3333-4333-8333-333333333333'
const SPEC_PROPOSED_UUID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
const SPEC_DRAFT_UUID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
const SPEC_READY_UUID = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
const SPEC_DISMISSED_UUID = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
const SPEC_CREATED_UUID = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee'

function createDeferred<T>(): {
    promise: Promise<T>
    resolve: (value: T) => void
    reject: (error?: unknown) => void
} {
    let resolve!: (value: T) => void
    let reject!: (error?: unknown) => void
    const promise = new Promise<T>((res, rej) => {
        resolve = res
        reject = rej
    })
    return { promise, resolve, reject }
}

const BOTH_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

function makeSpace(overrides: Partial<SpaceApi> = {}): SpaceApi {
    return {
        id: SPACE_UUID,
        name: 'Checkout',
        description: 'Cart and payment flows.',
        collection_id: '22222222-2222-4222-8222-222222222222',
        collection_path: 'Checkout',
        context_notebook_short_id: 'nb-context',
        goals: [],
        counts: { open_reports: 3, scouts: 1, open_specs: 3 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
        ...overrides,
    }
}

function makeSpec(id: string, state: SignalSpaceSpecStateEnumApi, overrides: Partial<SpaceSpecApi> = {}): SpaceSpecApi {
    return {
        id,
        title: `Spec ${id.slice(0, 4)}`,
        state,
        owner: null,
        proposed_by: { kind: SpaceSpecProposerKindEnumApi.Scout, name: 'signals-scout-errors' },
        evidence: [
            {
                report_id: '99999999-9999-4999-8999-999999999999',
                title: 'Card retry storm on mobile web',
                status: SignalReportStatusEnumApi.Ready,
            },
        ],
        evidence_count: 1,
        notebook_short_id: `nb-${id.slice(0, 6)}`,
        body_version: 1,
        created_at: '2026-12-04T10:00:00Z',
        updated_at: '2026-12-04T12:00:00Z',
        ...overrides,
    }
}

function makeSpecDetail(
    id: string,
    state: SignalSpaceSpecStateEnumApi,
    bodyMarkdown = '## Problem\n\nRetries pile up on slow connections.',
    overrides: Partial<SpaceSpecDetailApi> = {}
): SpaceSpecDetailApi {
    return {
        ...makeSpec(id, state, overrides),
        body_markdown: bodyMarkdown,
        ...overrides,
    }
}

describe('spaceSpecsLogic', () => {
    let logic: ReturnType<typeof spaceSpecsLogic.build> | null = null
    let parentSpaceLogic: ReturnType<typeof spaceLogic.build> | null = null

    beforeEach(() => {
        initKeaTests()
        featureFlagLogic.mount()
        jest.mocked(writeToClipboard).mockClear().mockResolvedValue('copied')
        jest.mocked(toast.success).mockClear()
        jest.mocked(toast.error).mockClear()
    })

    afterEach(() => {
        cleanup()
        logic?.unmount()
        parentSpaceLogic?.unmount()
        logic = null
        parentSpaceLogic = null
        localStorage.clear()
        jest.restoreAllMocks()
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
            'self-driving-quill-ui is control',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'control',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
            },
        ],
    ])('renders nothing and sends no specs requests when %s', async (_label, flags) => {
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    requests += 1
                    return [200, makeSpace()]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => {
                    requests += 1
                    return [200, { count: 0, next: null, previous: null, results: [] }]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': () => {
                    requests += 1
                    return [200, makeSpecDetail(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], flags)
        router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_PROPOSED_UUID))

        const { container } = render(<SpaceSpecsTab spaceId={SPACE_UUID} />)
        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        await expectLogic(logic).toFinishAllListeners()

        expect(container.firstChild).toBeNull()
        expect(requests).toBe(0)
        expect(logic.values.specs).toEqual([])
        expect(logic.values.selectedSpecId).toBeNull()
    })

    it('sends no requests before feature flags arrive even when persisted flags are enabled, then loads once flags arrive', async () => {
        let listRequests = 0
        let detailRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => {
                    listRequests += 1
                    return [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: [makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)],
                        },
                    ]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': () => {
                    detailRequests += 1
                    return [200, makeSpecDetail(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)]
                },
            },
        })
        // Persist all gate inputs as enabled, then reset Kea so receivedFeatureFlags starts false.
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        initKeaTests()
        featureFlagLogic.mount()
        expect(featureFlagLogic.values.receivedFeatureFlags).toBe(false)
        expect(isSelfDrivingSpacesEnabled(featureFlagLogic.values.featureFlags)).toBe(true)

        router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_PROPOSED_UUID))

        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(listRequests).toBe(0)
        expect(detailRequests).toBe(0)
        expect(logic.values.selectedSpecId).toBeNull()

        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess', 'loadSpecDetailSuccess']).toFinishAllListeners()

        expect(listRequests).toBe(1)
        expect(detailRequests).toBe(1)
        expect(logic.values.selectedSpecId).toBe(SPEC_PROPOSED_UUID)
        expect(logic.values.currentSpecDetail?.id).toBe(SPEC_PROPOSED_UUID)
    })

    it('stays in loading state when team id is not known yet, then loads specs once team arrives', async () => {
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => {
                    requests += 1
                    return [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: [makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft)],
                        },
                    ]
                },
            },
        })
        teamLogic.actions.loadCurrentTeamSuccess(null)
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests).toBe(0)
        expect(logic.values.specsLoading).toBe(true)
        expect(logic.values.specsLoaded).toBe(false)

        teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()

        expect(requests).toBe(1)
        expect(logic.values.specsLoading).toBe(false)
        expect(logic.values.specs).toHaveLength(1)
    })

    it('loads all pages, groups by state order, hides dismissed behind a filter, and switches Needs you', async () => {
        const page1: PaginatedSpaceSpecListApi = {
            count: 4,
            next: `/api/projects/997/signals/spaces/${SPACE_UUID}/specs/?limit=2&offset=2`,
            previous: null,
            results: [
                makeSpec(SPEC_READY_UUID, SignalSpaceSpecStateEnumApi.Ready),
                makeSpec(SPEC_DISMISSED_UUID, SignalSpaceSpecStateEnumApi.Dismissed),
            ],
        }
        const page2: PaginatedSpaceSpecListApi = {
            count: 4,
            next: null,
            previous: `/api/projects/997/signals/spaces/${SPACE_UUID}/specs/?limit=2&offset=0`,
            results: [
                makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft),
                makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed),
            ],
        }

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': ({ request }) => {
                    const offset = new URL(request.url).searchParams.get('offset')
                    return [200, offset === '2' ? page2 : page1]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()

        expect(logic.values.proposedCount).toBe(1)
        expect(logic.values.dismissedCount).toBe(1)
        expect(logic.values.groupedSpecs.map((group) => group.state)).toEqual([
            SignalSpaceSpecStateEnumApi.Proposed,
            SignalSpaceSpecStateEnumApi.Draft,
            SignalSpaceSpecStateEnumApi.Ready,
        ])

        logic.actions.setViewFilter('needs_you')
        expect(logic.values.groupedSpecs.map((group) => group.state)).toEqual([SignalSpaceSpecStateEnumApi.Proposed])

        logic.actions.setShowDismissed(true)
        expect(logic.values.viewFilter).toBe('all')
        expect(logic.values.groupedSpecs.map((group) => group.state)).toEqual([
            SignalSpaceSpecStateEnumApi.Proposed,
            SignalSpaceSpecStateEnumApi.Draft,
            SignalSpaceSpecStateEnumApi.Ready,
            SignalSpaceSpecStateEnumApi.Dismissed,
        ])
    })

    it.each([
        [
            'feature flags turn off',
            () => {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...BOTH_FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                })
            },
        ],
        [
            'team becomes unknown',
            () => {
                teamLogic.actions.loadCurrentTeamSuccess(null)
            },
        ],
    ])('stops requesting further pages when %s mid-pagination', async (_label, invalidateGate) => {
        const page1Deferred = createDeferred<PaginatedSpaceSpecListApi>()
        let page2Requests = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': async ({ request }) => {
                    const offset = new URL(request.url).searchParams.get('offset')
                    if (offset === '2') {
                        page2Requests += 1
                        return [
                            200,
                            {
                                count: 2,
                                next: null,
                                previous: null,
                                results: [makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft)],
                            },
                        ]
                    }
                    return [200, await page1Deferred.promise]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()

        invalidateGate()
        page1Deferred.resolve({
            count: 2,
            next: `/api/projects/997/signals/spaces/${SPACE_UUID}/specs/?limit=1&offset=2`,
            previous: null,
            results: [makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)],
        })
        await expectLogic(logic).toFinishAllListeners()

        expect(page2Requests).toBe(0)
        expect(logic.values.specsLoaded).toBe(false)
        expect(logic.values.specsUnavailable).toBe(false)
    })

    it('opens the drawer on load from uppercase ?spec=<id>, preserves other search params, and supports prev/next navigation', async () => {
        const specs = [
            makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed),
            makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft),
        ]
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: specs.length, next: null, previous: null, results: specs },
                ],
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': ({ params }) => {
                    const id = String(params.spec_id)
                    const state =
                        id === SPEC_PROPOSED_UUID
                            ? SignalSpaceSpecStateEnumApi.Proposed
                            : SignalSpaceSpecStateEnumApi.Draft
                    return [200, makeSpecDetail(id, state, `Body for ${id}`)]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs', { spec: SPEC_PROPOSED_UUID.toUpperCase(), keep: 'yes' }))

        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess', 'loadSpecDetailSuccess']).toFinishAllListeners()

        expect(logic.values.selectedSpecId).toBe(SPEC_PROPOSED_UUID)
        expect(logic.values.specDetailResolving).toBe(false)
        expect(logic.values.currentSpecDetail?.body_markdown).toBe(`Body for ${SPEC_PROPOSED_UUID}`)
        expect(logic.values.previousSpecId).toBeNull()
        expect(logic.values.nextSpecId).toBe(SPEC_DRAFT_UUID)

        logic.actions.openNextSpec()
        await expectLogic(logic).toDispatchActions(['loadSpecDetailSuccess']).toFinishAllListeners()

        expect(router.values.searchParams.spec).toBe(SPEC_DRAFT_UUID)
        expect(router.values.searchParams.keep).toBe('yes')
        expect(logic.values.currentSpecDetail?.body_markdown).toBe(`Body for ${SPEC_DRAFT_UUID}`)
        expect(logic.values.previousSpecId).toBe(SPEC_PROPOSED_UUID)
        expect(logic.values.nextSpecId).toBeNull()

        logic.actions.closeSpec()
        await expectLogic(logic).toFinishAllListeners()

        expect(router.values.searchParams.spec).toBeUndefined()
        expect(router.values.searchParams.keep).toBe('yes')
        expect(logic.values.selectedSpecId).toBeNull()
    })

    it.each(['not-a-uuid', '__proto__', 'constructor'])(
        'shows spec not found without crashing or fetching for invalid ?spec=%s',
        async (invalidSpecId) => {
            let detailRequests = 0
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                        200,
                        { count: 0, next: null, previous: null, results: [] },
                    ],
                    '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': () => {
                        detailRequests += 1
                        return [404, { detail: 'Spec not found.' }]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
            router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs', { spec: invalidSpecId }))

            render(<SpaceSpecsTab spaceId={SPACE_UUID} />)
            logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
            await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()

            expect(detailRequests).toBe(0)
            expect(logic.values.isSelectedSpecNotFound).toBe(true)
            expect(logic.values.actionError).toBeNull()
            expect(logic.values.selectedSpecSummary).toBeNull()
            expect(document.querySelector('[data-attr="inbox-space-spec-drawer-not-found"]')).not.toBeNull()
        }
    )

    it('ignores ?spec= when the URL belongs to another space', async () => {
        let spaceADetailRequests = 0
        const captureSpy = jest.spyOn(posthog, 'capture')

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': ({ params }) => {
                    if (String(params.id) === SPACE_UUID) {
                        spaceADetailRequests += 1
                    }
                    return [404, { detail: 'Spec not found.' }]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()
        captureSpy.mockClear()

        router.actions.push(inboxSpaceSpecUrl(OTHER_SPACE_UUID, SPEC_DRAFT_UUID))
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.selectedSpecId).toBeNull()
        expect(spaceADetailRequests).toBe(0)
        expect(captureSpy).not.toHaveBeenCalledWith(SPACE_SPECS_EVENTS.SPEC_OPENED, expect.anything())
    })

    it.each([
        [403, 'succeeds'],
        [404, 'succeeds'],
        [403, 'fails'],
        [404, 'fails'],
    ] as const)(
        'ignores a late %i failure for an earlier spec after navigating to another spec that %s',
        async (lateStatus, specBOutcome) => {
            const specADeferred = createDeferred<[number, Record<string, string>]>()

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                        200,
                        {
                            count: 2,
                            next: null,
                            previous: null,
                            results: [
                                makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed),
                                makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft),
                            ],
                        },
                    ],
                    '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': async ({ params }) => {
                        const id = String(params.spec_id)
                        if (id === SPEC_PROPOSED_UUID) {
                            return await specADeferred.promise
                        }
                        if (specBOutcome === 'fails') {
                            return [500, { detail: 'Spec B failed.' }]
                        }
                        return [200, makeSpecDetail(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft, 'Body B')]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
            router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_PROPOSED_UUID))

            logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadSpecsSuccess'])

            logic.actions.openSpec(SPEC_DRAFT_UUID, 'nav')
            await expectLogic(logic).toDispatchActions([
                specBOutcome === 'fails' ? 'loadSpecDetailFailure' : 'loadSpecDetailSuccess',
            ])

            specADeferred.resolve([lateStatus, { detail: 'Late error for spec A.' }])
            await expectLogic(logic).toFinishAllListeners()

            if (specBOutcome === 'fails') {
                expect(logic.values.currentSpecDetail).toBeNull()
                expect(logic.values.specDetailError).toBe('Spec B failed.')
            } else {
                expect(logic.values.currentSpecDetail?.id).toBe(SPEC_DRAFT_UUID)
                expect(logic.values.specDetailError).toBeNull()
            }
            expect(logic.values.specDetailForbidden).toBe(false)
            expect(logic.values.specDetailNotFound).toBe(false)
            expect(logic.values.specDetailResolving).toBe(false)
        }
    )

    it.each(['same mount', 'across remount'] as const)(
        'preserves a committed state transition when an older detail GET resolves afterward (%s)',
        async (mode) => {
            const staleDetailDeferred = createDeferred<SpaceSpecDetailApi>()
            const patchDeferred = createDeferred<SpaceSpecApi>()
            const proposed = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)
            const accepted = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft)

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                        200,
                        { count: 1, next: null, previous: null, results: [proposed] },
                    ],
                    '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': async () => [
                        200,
                        await staleDetailDeferred.promise,
                    ],
                },
                patch: {
                    '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': async () => [
                        200,
                        await patchDeferred.promise,
                    ],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
            router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

            if (mode === 'across remount') {
                parentSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
                parentSpaceLogic.mount()
                const firstMount = spaceSpecsLogic({ spaceId: SPACE_UUID })
                firstMount.mount()
                await expectLogic(firstMount).toDispatchActions(['loadSpecsSuccess'])

                firstMount.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft, 'row')
                firstMount.unmount()

                logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
                logic.mount()
                await expectLogic(logic).toDispatchActions(['loadSpecsSuccess'])
                logic.actions.openSpec(SPEC_PROPOSED_UUID, 'row')

                patchDeferred.resolve(accepted)
                await expectLogic(logic).toDispatchActions(['specStateUpdated'])
            } else {
                logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
                logic.mount()
                await expectLogic(logic).toDispatchActions(['loadSpecsSuccess'])

                // Open the spec so its detail GET reads before the PATCH commits.
                logic.actions.openSpec(SPEC_PROPOSED_UUID, 'row')
                logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft, 'row')
                patchDeferred.resolve(accepted)
                await expectLogic(logic).toDispatchActions(['specStateUpdated'])
            }

            staleDetailDeferred.resolve(
                makeSpecDetail(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed, 'Keep full body.')
            )
            await expectLogic(logic).toDispatchActions(['loadSpecDetailSuccess']).toFinishAllListeners()

            expect(logic.values.specs[0].state).toBe(SignalSpaceSpecStateEnumApi.Draft)
            expect(logic.values.currentSpecDetail?.state).toBe(SignalSpaceSpecStateEnumApi.Draft)
            expect(logic.values.currentSpecDetail?.body_markdown).toBe('Keep full body.')
        }
    )

    it('treats 403 on spec retrieve as a distinct restricted state rather than a retryable error', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': () => [
                    403,
                    { detail: 'You do not have access to this notebook.' },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_DRAFT_UUID))

        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpecDetailFailure']).toFinishAllListeners()

        expect(logic.values.specDetailForbidden).toBe(true)
        expect(logic.values.specDetailError).toBeNull()
        expect(logic.values.specDetailResolving).toBe(false)
    })

    it('transitions spec state via PATCH, preserves body_markdown in drawer, refreshes space counts, and ties 400 errors to their spec', async () => {
        let spaceFetchCount = 0
        let lastPatchBody: PatchedSpaceSpecUpdateApi | null = null
        let specAPatchDeferred: ReturnType<typeof createDeferred<[number, Record<string, any>]>> | null = null

        const proposed = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)
        const accepted = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft)
        const draftB = makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft)
        const readyB = makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Ready)

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceFetchCount += 1
                    return [200, makeSpace()]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 2, next: null, previous: null, results: [proposed, draftB] },
                ],
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': ({ params }) => {
                    const id = String(params.spec_id)
                    if (id === SPEC_DRAFT_UUID) {
                        return [200, makeSpecDetail(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft, 'Body B.')]
                    }
                    return [
                        200,
                        makeSpecDetail(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed, 'Keep this body.'),
                    ]
                },
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': async ({ params, request }) => {
                    const id = String(params.spec_id)
                    lastPatchBody = (await request.json()) as PatchedSpaceSpecUpdateApi
                    if (id === SPEC_PROPOSED_UUID && specAPatchDeferred) {
                        return await specAPatchDeferred.promise
                    }
                    if (id === SPEC_DRAFT_UUID) {
                        return [200, readyB]
                    }
                    return [200, accepted]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_PROPOSED_UUID))

        parentSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentSpaceLogic.mount()
        const { container } = render(<SpaceSpecsTab spaceId={SPACE_UUID} />)
        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess', 'loadSpecDetailSuccess']).toFinishAllListeners()

        const fetchesBefore = spaceFetchCount
        logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft, 'drawer')
        await expectLogic(logic).toDispatchActions(['specStateUpdated']).toFinishAllListeners()
        await expectLogic(parentSpaceLogic).toFinishAllListeners()

        expect(lastPatchBody).toEqual({ state: SignalSpaceSpecStateEnumApi.Draft })
        expect(logic.values.specs[0].state).toBe(SignalSpaceSpecStateEnumApi.Draft)
        expect(logic.values.currentSpecDetail?.state).toBe(SignalSpaceSpecStateEnumApi.Draft)
        expect(logic.values.currentSpecDetail?.body_markdown).toBe('Keep this body.')
        expect(spaceFetchCount).toBeGreaterThan(fetchesBefore)

        // Staying on spec A reports the failure inline in the open drawer alert only (no duplicate toast).
        specAPatchDeferred = createDeferred<[number, Record<string, any>]>()
        logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Done, 'drawer')
        specAPatchDeferred.resolve([400, { detail: 'Cannot move from draft to done.' }])
        await expectLogic(logic).toDispatchActions(['specStateUpdateFailed']).toFinishAllListeners()

        expect(logic.values.actionError).toBe('Cannot move from draft to done.')
        await waitFor(() => {
            const drawerAlert = document.querySelector('[data-attr="inbox-space-spec-drawer-action-error"]')
            expect(drawerAlert).not.toBeNull()
            expect(drawerAlert?.textContent).toContain('Cannot move from draft to done.')
        })
        expect(toast.error).not.toHaveBeenCalled()

        // Navigating to spec B hides A's inline error; a successful write on B does not clear A's drawer error.
        logic.actions.openSpec(SPEC_DRAFT_UUID, 'nav')
        await expectLogic(logic).toDispatchActions(['loadSpecDetailSuccess'])
        expect(logic.values.actionError).toBeNull()

        logic.actions.transitionSpecState(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Ready, 'drawer')
        await expectLogic(logic).toDispatchActions(['specStateUpdated']).toFinishAllListeners()
        expect(logic.values.actionErrorsBySpecId[SPEC_PROPOSED_UUID]).toBe('Cannot move from draft to done.')

        logic.actions.openSpec(SPEC_PROPOSED_UUID, 'nav')
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.actionError).toBe('Cannot move from draft to done.')

        // Move to spec B while A's PATCH is in flight: A's failure toasts naming A and is NOT kept inline.
        specAPatchDeferred = createDeferred<[number, Record<string, any>]>()
        logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Done, 'drawer')
        logic.actions.openSpec(SPEC_DRAFT_UUID, 'nav')
        await expectLogic(logic).toDispatchActions(['loadSpecDetailSuccess'])

        specAPatchDeferred.resolve([400, { detail: 'Cannot move from draft to done.' }])
        await expectLogic(parentSpaceLogic).toDispatchActions(['markWriteSettled']).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.actionError).toBeNull()
        expect(logic.values.actionErrorsBySpecId[SPEC_PROPOSED_UUID]).toBeUndefined()
        expect(toast.error).toHaveBeenCalledTimes(1)
        expect(toast.error).toHaveBeenCalledWith({
            title: `Could not update "${proposed.title}"`,
            description: 'Cannot move from draft to done.',
        })

        logic.actions.openSpec(SPEC_PROPOSED_UUID, 'nav')
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.actionError).toBeNull()
        expect(document.querySelector('[data-attr="inbox-space-spec-drawer-action-error"]')).toBeNull()

        // With no drawer open, a failing row transition reports once via toast and does not linger in the drawer.
        jest.mocked(toast.error).mockClear()
        logic.actions.closeSpec()
        await expectLogic(logic).toFinishAllListeners()

        specAPatchDeferred = createDeferred<[number, Record<string, any>]>()
        logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Done, 'row')
        specAPatchDeferred.resolve([400, { detail: 'Cannot move from draft to done.' }])
        await expectLogic(parentSpaceLogic).toDispatchActions(['markWriteSettled']).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.selectedSpecId).toBeNull()
        expect(logic.values.actionErrorsBySpecId[SPEC_PROPOSED_UUID]).toBeUndefined()
        expect(toast.error).toHaveBeenCalledTimes(1)
        expect(toast.error).toHaveBeenCalledWith({
            title: `Could not update "${proposed.title}"`,
            description: 'Cannot move from draft to done.',
        })
        expect(container.querySelector('[data-attr="inbox-space-spec-row-error"]')).toBeNull()

        logic.actions.openSpec(SPEC_PROPOSED_UUID, 'row')
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.actionError).toBeNull()
        expect(document.querySelector('[data-attr="inbox-space-spec-drawer-action-error"]')).toBeNull()
    })

    it.each<[string, 'drawer' | 'row', Array<[{ title: string }]>]>([
        ['skips the success toast when transitioning a spec that is open in the drawer', 'drawer', []],
        [
            'shows the success toast when transitioning a spec from the list with the drawer closed',
            'row',
            [[{ title: 'Marked ready' }]],
        ],
    ])('%s', async (_label, source, expectedToastCalls) => {
        const draft = makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft)
        const ready = makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Ready)

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [draft] },
                ],
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': () => [
                    200,
                    makeSpecDetail(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft),
                ],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': () => [200, ready],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(
            source === 'drawer' ? inboxSpaceSpecUrl(SPACE_UUID, SPEC_DRAFT_UUID) : inboxSpaceUrl(SPACE_UUID, 'specs')
        )

        parentSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentSpaceLogic.mount()
        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic)
            .toDispatchActions(
                source === 'drawer' ? ['loadSpecsSuccess', 'loadSpecDetailSuccess'] : ['loadSpecsSuccess']
            )
            .toFinishAllListeners()

        logic.actions.transitionSpecState(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Ready, source)
        await expectLogic(logic).toDispatchActions(['specStateUpdated']).toFinishAllListeners()
        await expectLogic(parentSpaceLogic).toFinishAllListeners()

        expect(logic.values.specs[0].state).toBe(SignalSpaceSpecStateEnumApi.Ready)
        expect(jest.mocked(toast.success).mock.calls).toEqual(expectedToastCalls)
    })

    it('keeps a spec transition locked across a Specs tab switch so a second write cannot race the first PATCH', async () => {
        const acceptDeferred = createDeferred<[number, SpaceSpecApi]>()
        const proposed = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)
        const draft = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft)
        const ready = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Ready)
        let serverState: SpaceSpecApi = proposed
        let patchCount = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [serverState] },
                ],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': async ({ request }) => {
                    patchCount += 1
                    const body = (await request.json()) as PatchedSpaceSpecUpdateApi
                    if (patchCount === 1) {
                        serverState = draft
                        return await acceptDeferred.promise
                    }
                    serverState = body.state === SignalSpaceSpecStateEnumApi.Ready ? ready : draft
                    return [200, serverState]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        parentSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentSpaceLogic.mount()
        const firstMount = spaceSpecsLogic({ spaceId: SPACE_UUID })
        firstMount.mount()
        await expectLogic(firstMount).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()

        // Start Accept PATCH, leave Specs tab, and return while the server already committed Draft.
        firstMount.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft, 'row')
        await waitFor(() => {
            expect(patchCount).toBe(1)
        })
        firstMount.unmount()

        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess'])

        // The remounted tab still sees the spec as updating and refuses a competing Mark ready PATCH.
        expect(logic.values.updatingSpecIds[SPEC_PROPOSED_UUID]).toBe(true)
        logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Ready, 'row')
        expect(patchCount).toBe(1)

        // Release the first PATCH; once settled, Mark ready can proceed and lands in Ready.
        acceptDeferred.resolve([200, draft])
        await expectLogic(parentSpaceLogic).toDispatchActions(['markWriteSettled']).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.updatingSpecIds[SPEC_PROPOSED_UUID]).toBeUndefined()
        expect(patchCount).toBe(1)

        logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Ready, 'row')
        await expectLogic(logic).toDispatchActions(['specStateUpdated']).toFinishAllListeners()
        expect(patchCount).toBe(2)
        expect(logic.values.specs[0].state).toBe(SignalSpaceSpecStateEnumApi.Ready)
    })

    it.each<[string, 'success' | 'failure', () => void]>([
        [
            'succeeds after self-driving-spaces turns off',
            'success',
            () => {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...BOTH_FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                })
            },
        ],
        [
            'fails after self-driving-spaces turns off',
            'failure',
            () => {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...BOTH_FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                })
            },
        ],
        [
            'succeeds after the current team becomes unknown',
            'success',
            () => {
                teamLogic.actions.loadCurrentTeamSuccess(null)
            },
        ],
        [
            'fails after the current team becomes unknown',
            'failure',
            () => {
                teamLogic.actions.loadCurrentTeamSuccess(null)
            },
        ],
    ])('shows no toast when a spec PATCH %s', async (_label, outcome, invalidate) => {
        const patchDeferred = createDeferred<[number, Record<string, any>]>()
        const proposed = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)
        const accepted = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft)
        let spaceFetchCount = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceFetchCount += 1
                    return [200, makeSpace()]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [proposed] },
                ],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': async () => await patchDeferred.promise,
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        parentSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentSpaceLogic.mount()
        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()
        const fetchesBefore = spaceFetchCount

        logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft, 'row')
        invalidate()
        logic.unmount()
        logic = null

        patchDeferred.resolve(outcome === 'success' ? [200, accepted] : [500, { detail: 'Server error' }])
        await expectLogic(parentSpaceLogic).toDispatchActions(['markWriteSettled']).toFinishAllListeners()

        expect(toast.success).not.toHaveBeenCalled()
        expect(toast.error).not.toHaveBeenCalled()
        expect(spaceFetchCount).toBe(fetchesBefore)
    })

    it('copies the agent prompt naming inbox-space-specs-get, space id, and spec id', async () => {
        const readySpec = makeSpec(SPEC_READY_UUID, SignalSpaceSpecStateEnumApi.Ready, {
            title: 'Add webhook retry jitter',
        })
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [readySpec] },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()

        logic.actions.copySpecPrompt(readySpec, 'row')
        await expectLogic(logic).toFinishAllListeners()

        const copiedPrompt = jest.mocked(writeToClipboard).mock.calls[0]?.[0]
        expect(copiedPrompt).toContain('inbox-space-specs-get')
        expect(copiedPrompt).toContain(SPACE_UUID)
        expect(copiedPrompt).toContain(SPEC_READY_UUID)
        expect(toast.success).toHaveBeenCalledWith({ title: 'Prompt copied for your agent' })
    })

    it('creates a draft spec from the dialog, opens it in the drawer, and validates empty titles', async () => {
        let receivedCreateBody: SpaceSpecCreateApi | null = null
        const created = makeSpec(SPEC_CREATED_UUID, SignalSpaceSpecStateEnumApi.Draft, {
            title: 'Simplify billing retry screen',
        })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': () => [
                    200,
                    makeSpecDetail(SPEC_CREATED_UUID, SignalSpaceSpecStateEnumApi.Draft, '## Plan\n\nReduce steps.'),
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/specs/': async ({ request }) => {
                    receivedCreateBody = (await request.json()) as SpaceSpecCreateApi
                    return [201, created]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()

        logic.actions.openCreateDialog('toolbar')
        logic.actions.submitCreateSpec()
        await expectLogic(logic).toDispatchActions(['createSpecFailed']).toFinishAllListeners()
        expect(logic.values.createTitleError).toBe('Give the spec a title.')
        expect(receivedCreateBody).toBeNull()

        logic.actions.setDraftTitle('  Simplify billing retry screen  ')
        logic.actions.setDraftBody('## Plan\n\nReduce steps.')
        logic.actions.submitCreateSpec()
        await expectLogic(logic)
            .toDispatchActions(['createSpecSucceeded', 'openSpec', 'loadSpecDetailSuccess'])
            .toFinishAllListeners()

        expect(receivedCreateBody).toEqual({
            title: 'Simplify billing retry screen',
            body_markdown: '## Plan\n\nReduce steps.',
        })
        expect(logic.values.createDialogOpen).toBe(false)
        expect(logic.values.specs.map((spec) => spec.id)).toEqual([SPEC_CREATED_UUID])
        expect(router.values.searchParams.spec).toBe(SPEC_CREATED_UUID)
        expect(logic.values.currentSpecDetail?.body_markdown).toBe('## Plan\n\nReduce steps.')
    })

    it('keeps count refresh without closing a new draft or navigating when an earlier mount create resolves', async () => {
        const createPostDeferred = createDeferred<SpaceSpecApi>()
        let spaceFetchCount = 0
        const created = makeSpec(SPEC_CREATED_UUID, SignalSpaceSpecStateEnumApi.Draft, {
            title: 'First draft',
        })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceFetchCount += 1
                    return [200, makeSpace()]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/specs/': async () => [201, await createPostDeferred.promise],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        parentSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentSpaceLogic.mount()
        const firstMount = spaceSpecsLogic({ spaceId: SPACE_UUID })
        firstMount.mount()
        await expectLogic(firstMount).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()

        firstMount.actions.openCreateDialog('toolbar')
        firstMount.actions.setDraftTitle('First draft')
        firstMount.actions.submitCreateSpec()

        // Leave the tab while the first POST is still in flight, then return and start another draft.
        firstMount.unmount()
        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpecsSuccess'])

        logic.actions.openCreateDialog('toolbar')
        logic.actions.setDraftTitle('Second draft')
        logic.actions.setDraftBody('Keep editing this body')

        const fetchesBefore = spaceFetchCount
        createPostDeferred.resolve(created)
        await expectLogic(logic).toFinishAllListeners()
        await expectLogic(parentSpaceLogic).toFinishAllListeners()

        expect(spaceFetchCount).toBeGreaterThan(fetchesBefore)
        expect(logic.values.createDialogOpen).toBe(true)
        expect(logic.values.draftTitle).toBe('Second draft')
        expect(logic.values.draftBody).toBe('Keep editing this body')
        expect(router.values.searchParams.spec).toBeUndefined()
        expect(logic.values.specs.map((spec) => spec.id)).toEqual([SPEC_CREATED_UUID])
    })

    it.each(['create', 'transition'] as const)(
        'keeps a failed list retryable after a successful %s',
        async (writeKind) => {
            let listShouldFail = true
            const existing = makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft)
            const created = makeSpec(SPEC_CREATED_UUID, SignalSpaceSpecStateEnumApi.Draft, { title: 'New spec' })
            const updated = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft)

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => {
                        if (listShouldFail) {
                            return [500, { detail: 'Temporary error.' }]
                        }
                        const extra = writeKind === 'create' ? created : updated
                        return [200, { count: 2, next: null, previous: null, results: [existing, extra] }]
                    },
                    '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': ({ params }) => [
                        200,
                        makeSpecDetail(String(params.spec_id), SignalSpaceSpecStateEnumApi.Proposed),
                    ],
                },
                post: {
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => [201, created],
                },
                patch: {
                    '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': () => [200, updated],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
            router.actions.push(
                writeKind === 'transition'
                    ? inboxSpaceSpecUrl(SPACE_UUID, SPEC_PROPOSED_UUID)
                    : inboxSpaceUrl(SPACE_UUID, 'specs')
            )

            const { container } = render(<SpaceSpecsTab spaceId={SPACE_UUID} />)
            logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
            await expectLogic(logic).toDispatchActions(['loadSpecsFailure']).toFinishAllListeners()

            expect(logic.values.specsLoaded).toBe(false)
            expect(container.querySelector('[data-attr="inbox-space-specs-error"]')).not.toBeNull()
            expect(container.querySelector('[data-attr="inbox-space-specs-retry"]')).not.toBeNull()

            if (writeKind === 'create') {
                logic.actions.openCreateDialog('toolbar')
                logic.actions.setDraftTitle('New spec')
                logic.actions.submitCreateSpec()
                await expectLogic(logic).toDispatchActions(['createSpecSucceeded']).toFinishAllListeners()
            } else {
                logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft, 'drawer')
                await expectLogic(logic).toDispatchActions(['specStateUpdated']).toFinishAllListeners()
            }

            expect(logic.values.specsLoaded).toBe(false)
            expect(logic.values.specsUnavailable).toBe(true)
            expect(container.querySelector('[data-attr="inbox-space-specs-error"]')).not.toBeNull()
            expect(container.querySelector('[data-attr="inbox-space-specs-retry"]')).not.toBeNull()

            listShouldFail = false
            logic.actions.loadSpecs()
            await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()

            expect(logic.values.specsLoaded).toBe(true)
            expect(logic.values.specs).toHaveLength(2)
            expect(container.querySelector('[data-attr="inbox-space-specs-error"]')).toBeNull()
        }
    )

    it.each([
        [403, 'inbox-space-specs-forbidden', false],
        [500, 'inbox-space-specs-error', true],
    ])('renders %i list failures with %s and retry=%s', async (status, expectedAttr, expectRetry) => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [status, { detail: 'Unavailable.' }],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        const { container } = render(<SpaceSpecsTab spaceId={SPACE_UUID} />)
        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        await expectLogic(logic).toDispatchActions(['loadSpecsFailure']).toFinishAllListeners()

        expect(logic.values.specsErrorStatus).toBe(status)
        expect(container.querySelector(`[data-attr="${expectedAttr}"]`)).not.toBeNull()
        expect(Boolean(container.querySelector('[data-attr="inbox-space-specs-retry"]'))).toBe(expectRetry)
    })

    it('reloads the space through spaceLogic when listing specs returns 404', async () => {
        let spaceDeleted = false
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () =>
                    spaceDeleted ? [404, { detail: 'Space not found.' }] : [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [404, { detail: 'Space not found.' }],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        parentSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentSpaceLogic.mount()
        await expectLogic(parentSpaceLogic).toDispatchActions(['loadSpaceSuccess']).toFinishAllListeners()

        spaceDeleted = true
        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpecsFailure']).toFinishAllListeners()
        await expectLogic(parentSpaceLogic).toDispatchActions(['loadSpaceFailure']).toFinishAllListeners()

        expect(logic.values.specsErrorStatus).toBe(404)
        expect(parentSpaceLogic.values.spaceMissing).toBe(true)
    })

    it('renders the specs refresh error inline when a reload fails while rows are on screen without a global toast', async () => {
        const toastSpy = jest.spyOn(lemonToast, 'error').mockReturnValue('')
        let calls = 0
        try {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => {
                        calls += 1
                        if (calls === 1) {
                            return [
                                200,
                                {
                                    count: 1,
                                    next: null,
                                    previous: null,
                                    results: [makeSpec(SPEC_DRAFT_UUID, SignalSpaceSpecStateEnumApi.Draft)],
                                },
                            ]
                        }
                        return [500, { detail: 'Refresh failed' }]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
            router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

            const { container } = render(<SpaceSpecsTab spaceId={SPACE_UUID} />)
            logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
            await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()

            logic.actions.loadSpecs()
            await expectLogic(logic).toDispatchActions(['loadSpecsFailure']).toFinishAllListeners()

            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-specs-refresh-error"]')).not.toBeNull()
            })
            expect(container.querySelector('[data-attr="inbox-space-specs-groups"]')).not.toBeNull()
            expect(toastSpy).not.toHaveBeenCalled()
        } finally {
            toastSpy.mockRestore()
        }
    })

    it.each<[string, 'create' | 'transition', 'teamChanged' | 'teamUnknown' | 'gateOff', 200 | 201 | 500]>([
        ['create when active team changes on success', 'create', 'teamChanged', 201],
        ['create when active team becomes unknown on error', 'create', 'teamUnknown', 500],
        ['create when gate turns off on success', 'create', 'gateOff', 201],
        ['transition when active team changes on success', 'transition', 'teamChanged', 200],
    ])(
        'drops a pending spec %s without inserting or refreshing and settles creatingSpec',
        async (_label, writeKind, transition, responseStatus) => {
            const writeDeferred = createDeferred<[number, SpaceSpecApi | Record<string, string>]>()
            const proposed = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)
            const accepted = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft)
            const created = makeSpec(SPEC_CREATED_UUID, SignalSpaceSpecStateEnumApi.Draft, { title: 'Team A spec' })
            const captureSpy = jest.spyOn(posthog, 'capture')
            let spaceFetchCount = 0
            let listFetchCount = 0

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/': () => {
                        listFetchCount += 1
                        return [200, { count: 1, next: null, previous: null, results: [makeSpace()] }]
                    },
                    '/api/projects/:team_id/signals/spaces/setup/': () => [
                        200,
                        { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                    ],
                    '/api/projects/:team_id/signals/spaces/:id/': () => {
                        spaceFetchCount += 1
                        return [200, makeSpace()]
                    },
                    '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                        200,
                        { count: 1, next: null, previous: null, results: [proposed] },
                    ],
                },
                post: {
                    '/api/projects/:team_id/signals/spaces/:id/specs/': async () => await writeDeferred.promise,
                },
                patch: {
                    '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': async () =>
                        await writeDeferred.promise,
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
            router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

            const listLogic = spacesListLogic()
            listLogic.mount()
            parentSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
            parentSpaceLogic.mount()
            logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
            logic.mount()
            try {
                await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()
                await expectLogic(listLogic).toFinishAllListeners()
                await expectLogic(parentSpaceLogic).toFinishAllListeners()

                if (writeKind === 'create') {
                    logic.actions.openCreateDialog('toolbar')
                    logic.actions.setDraftTitle('Team A spec')
                    logic.actions.submitCreateSpec()
                    expect(logic.values.creatingSpec).toBe(true)
                } else {
                    logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Draft, 'row')
                }

                // Invalidate team or gate while the write is pending.
                if (transition === 'teamChanged') {
                    teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: MOCK_DEFAULT_TEAM.id + 1 })
                    await expectLogic(listLogic).toDispatchActions(['loadSpacesSuccess'])
                    await expectLogic(parentSpaceLogic).toDispatchActions(['loadSpaceSuccess'])
                } else if (transition === 'teamUnknown') {
                    teamLogic.actions.loadCurrentTeamSuccess(null)
                } else {
                    featureFlagLogic.actions.setFeatureFlags([], {
                        ...BOTH_FLAGS_ON,
                        [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                    })
                }
                captureSpy.mockClear()
                const spaceFetchesBefore = spaceFetchCount
                const listFetchesBefore = listFetchCount

                writeDeferred.resolve(
                    responseStatus === 500
                        ? [500, { detail: 'Server error' }]
                        : [responseStatus, writeKind === 'create' ? created : accepted]
                )
                await expectLogic(logic).toFinishAllListeners()
                await expectLogic(listLogic).toFinishAllListeners()
                await expectLogic(parentSpaceLogic).toFinishAllListeners()

                expect(spaceFetchCount).toBe(spaceFetchesBefore)
                expect(listFetchCount).toBe(listFetchesBefore)
                expect(logic.values.creatingSpec).toBe(false)
                expect(logic.values.createFormError).toBeNull()
                expect(logic.values.specs.map((s) => s.id)).toEqual([SPEC_PROPOSED_UUID])
                expect(logic.values.specs[0].state).toBe(SignalSpaceSpecStateEnumApi.Proposed)
                expect(toast.success).not.toHaveBeenCalled()
                expect(
                    captureSpy.mock.calls.filter(([eventName]) =>
                        (Object.values(SPACE_SPECS_EVENTS) as string[]).includes(eventName)
                    )
                ).toEqual([])
            } finally {
                listLogic.unmount()
                captureSpy.mockRestore()
            }
        }
    )

    it('reconciles a mounted Overview proposed-spec list when a proposed spec is dismissed or accepted', async () => {
        const proposed = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)
        const dismissed = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Dismissed)
        let specIsProposed = true

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/:id/specs/': ({ request }) => {
                    const state = new URL(request.url).searchParams.get('state')
                    if (state === 'proposed') {
                        const results = specIsProposed ? [proposed] : []
                        return [200, { count: results.length, next: null, previous: null, results }]
                    }
                    return [
                        200,
                        { count: 1, next: null, previous: null, results: [specIsProposed ? proposed : dismissed] },
                    ]
                },
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': () => {
                    specIsProposed = false
                    return [200, dismissed]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        parentSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentSpaceLogic.mount()
        const overviewLogic = spaceOverviewLogic({ spaceId: SPACE_UUID })
        overviewLogic.mount()
        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        try {
            await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()
            await expectLogic(overviewLogic).toFinishAllListeners()
            expect(overviewLogic.values.proposedSpecsCount).toBe(1)

            logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Dismissed, 'row')
            await expectLogic(logic).toDispatchActions(['specStateUpdated']).toFinishAllListeners()
            await expectLogic(overviewLogic).toFinishAllListeners()

            expect(overviewLogic.values.proposedSpecsCount).toBe(0)
            expect(overviewLogic.values.proposedSpecs).toEqual([])
        } finally {
            overviewLogic.unmount()
        }
    })

    it('still refreshes spacesListLogic counts when a spec transition completes after leaving the space', async () => {
        const patchDeferred = createDeferred<[number, SpaceSpecApi]>()
        const proposed = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Proposed)
        const dismissed = makeSpec(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Dismissed)
        let listCalls = 0
        let openSpecCount = 1

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => {
                    listCalls += 1
                    return [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: [makeSpace({ counts: { open_reports: 2, scouts: 1, open_specs: openSpecCount } })],
                        },
                    ]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [proposed] },
                ],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/specs/:spec_id/': async () => await patchDeferred.promise,
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))

        const listLogic = spacesListLogic()
        listLogic.mount()
        parentSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
        parentSpaceLogic.mount()
        logic = spaceSpecsLogic({ spaceId: SPACE_UUID })
        logic.mount()
        try {
            await expectLogic(listLogic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()
            await expectLogic(logic).toDispatchActions(['loadSpecsSuccess']).toFinishAllListeners()
            const listCallsBefore = listCalls

            logic.actions.transitionSpecState(SPEC_PROPOSED_UUID, SignalSpaceSpecStateEnumApi.Dismissed, 'row')

            // Leave the space back to the Spaces list before the PATCH completes.
            logic.unmount()
            logic = null
            parentSpaceLogic.unmount()
            parentSpaceLogic = null

            openSpecCount = 0
            patchDeferred.resolve([200, dismissed])
            await expectLogic(listLogic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

            expect(listCalls).toBeGreaterThan(listCallsBefore)
            expect(listLogic.values.spaces[0]?.counts.open_specs).toBe(0)
        } finally {
            listLogic.unmount()
        }
    })
})
