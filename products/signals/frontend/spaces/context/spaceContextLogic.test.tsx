import { MOCK_DEFAULT_TEAM } from '~/lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { TooltipProvider } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    type PaginatedSpaceMemoryEntryListApi,
    type SpaceApi,
    type SpaceContextApi,
    type SpaceMemoryEntryApi,
    SpaceMemoryKindEnumApi,
    type UserBasicApi,
    UserTypeEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { INBOX_CLIENT } from '../../inbox/inboxAnalytics'
import { isSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import { spaceLogic } from '../spaceLogic'
import { spaceNotebookUrl } from '../spaceUrls'
import { SPACE_CONTEXT_EVENTS } from './spaceContextAnalytics'
import { spaceContextLogic } from './spaceContextLogic'
import { SpaceContextTab } from './SpaceContextTab'
import {
    MEMORY_PAGE_SIZE,
    formatContextEditor,
    formatMemoryKey,
    formatScoutName,
    parseMemoryNextPageParams,
} from './spaceContextUtils'

const SPACE_UUID = '11111111-1111-4111-8111-111111111111'
const COLLECTION_UUID = '22222222-2222-4222-8222-222222222222'

const BOTH_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

function makeSpace(overrides: Partial<SpaceApi> = {}): SpaceApi {
    return {
        id: SPACE_UUID,
        name: 'Checkout',
        description: 'Cart, payments, and receipts.',
        collection_id: COLLECTION_UUID,
        collection_path: 'Checkout',
        context_notebook_short_id: 'nb-checkout',
        goals: [],
        counts: { open_reports: 4, scouts: 2, open_specs: 1 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
        ...overrides,
    }
}

function makeContext(overrides: Partial<SpaceContextApi> = {}): SpaceContextApi {
    return {
        notebook_short_id: 'nb-checkout',
        markdown: '## What this space is for\n\nCart, checkout, and payment recovery.',
        version: 3,
        updated_at: '2026-12-05T10:30:00Z',
        updated_by: {
            id: 7,
            uuid: '77777777-7777-4777-8777-777777777777',
            distinct_id: 'user-7',
            first_name: 'Maya',
            last_name: 'Patel',
            email: 'maya@example.com',
            is_email_verified: true,
            type: UserTypeEnumApi.Human,
            hedgehog_config: null,
        },
        ...overrides,
    }
}

function makeMemoryEntry(overrides: Partial<SpaceMemoryEntryApi> = {}): SpaceMemoryEntryApi {
    return {
        key: 'learned:stripe-webhook-retries',
        content: 'Stripe retries failed webhooks with exponential backoff for 72 hours.',
        kind: SpaceMemoryKindEnumApi.Learned,
        scout_name: 'checkout-health-scout',
        updated_at: '2026-12-05T09:15:00Z',
        ...overrides,
    }
}

function makeMemoryPage(
    results: SpaceMemoryEntryApi[],
    overrides: Partial<PaginatedSpaceMemoryEntryListApi> = {}
): PaginatedSpaceMemoryEntryListApi {
    return {
        count: results.length,
        next: null,
        previous: null,
        results,
        ...overrides,
    }
}

describe('spaceContextLogic', () => {
    let logic: ReturnType<typeof spaceContextLogic.build> | null = null
    let mountedSpaceLogic: ReturnType<typeof spaceLogic.build> | null = null

    beforeEach(() => {
        window.localStorage.clear()
        initKeaTests()
        featureFlagLogic.mount()
    })

    afterEach(() => {
        cleanup()
        logic?.unmount()
        logic = null
        mountedSpaceLogic?.unmount()
        mountedSpaceLogic = null
        window.localStorage.clear()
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
    ])('sends no requests and renders nothing when %s', async (_label, flags) => {
        let contextRequests = 0
        let memoryRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                '/api/projects/:team_id/signals/spaces/:id/context/': () => {
                    contextRequests += 1
                    return [200, makeContext()]
                },
                '/api/projects/:team_id/signals/spaces/:id/memory/': () => {
                    memoryRequests += 1
                    return [200, makeMemoryPage([makeMemoryEntry()])]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], flags)

        const { container } = render(
            <TooltipProvider>
                <SpaceContextTab spaceId={SPACE_UUID} />
            </TooltipProvider>
        )
        logic = spaceContextLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(container.firstChild).toBeNull()
        expect(contextRequests).toBe(0)
        expect(memoryRequests).toBe(0)
        expect(logic.values.context).toBeNull()
        expect(logic.values.memoryEntries).toBeNull()
        expect(logic.values.contextResolving).toBe(false)
        expect(logic.values.memoryResolving).toBe(false)
    })

    it('holds requests while cached flags are enabled before receipt, then loads once flags arrive', async () => {
        // Seed persisted enabled flags in localStorage, then boot a fresh Kea context where receipt is false.
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        initKeaTests()
        featureFlagLogic.mount()

        expect(featureFlagLogic.values.receivedFeatureFlags).toBe(false)
        expect(isSelfDrivingSpacesEnabled(featureFlagLogic.values.featureFlags)).toBe(true)

        let contextRequests = 0
        let memoryRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/context/': () => {
                    contextRequests += 1
                    return [200, makeContext()]
                },
                '/api/projects/:team_id/signals/spaces/:id/memory/': () => {
                    memoryRequests += 1
                    return [200, makeMemoryPage([makeMemoryEntry()])]
                },
            },
        })

        const { container } = render(
            <TooltipProvider>
                <SpaceContextTab spaceId={SPACE_UUID} />
            </TooltipProvider>
        )
        logic = spaceContextLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(container.firstChild).toBeNull()
        expect(contextRequests).toBe(0)
        expect(memoryRequests).toBe(0)
        expect(logic.values.spacesEnabled).toBe(false)
        expect(logic.values.contextResolving).toBe(false)
        expect(logic.values.memoryResolving).toBe(false)

        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        await expectLogic(logic).toDispatchActions(['loadContextSuccess', 'loadMemorySuccess']).toFinishAllListeners()

        expect(contextRequests).toBe(1)
        expect(memoryRequests).toBe(1)
        expect(logic.values.spacesEnabled).toBe(true)
        expect(logic.values.context?.notebook_short_id).toBe('nb-checkout')
        expect(logic.values.memoryEntries).toHaveLength(1)
    })

    it('sends no requests when spaceId is not a UUID', async () => {
        let contextRequests = 0
        let memoryRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/context/': () => {
                    contextRequests += 1
                    return [200, makeContext()]
                },
                '/api/projects/:team_id/signals/spaces/:id/memory/': () => {
                    memoryRequests += 1
                    return [200, makeMemoryPage([])]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceContextLogic({ spaceId: 'not-a-uuid' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(contextRequests).toBe(0)
        expect(memoryRequests).toBe(0)
        expect(logic.values.contextResolving).toBe(false)
        expect(logic.values.memoryResolving).toBe(false)
    })

    it('waits in resolving state until team id and feature flags arrive, then loads context and page 1 of memory', async () => {
        let contextRequests = 0
        let memoryRequests = 0
        const requestedMemoryParams: Array<{ limit: string | null; offset: string | null }> = []

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/context/': () => {
                    contextRequests += 1
                    return [200, makeContext()]
                },
                '/api/projects/:team_id/signals/spaces/:id/memory/': ({ request }) => {
                    memoryRequests += 1
                    const url = new URL(request.url)
                    requestedMemoryParams.push({
                        limit: url.searchParams.get('limit'),
                        offset: url.searchParams.get('offset'),
                    })
                    return [200, makeMemoryPage([makeMemoryEntry()])]
                },
            },
        })

        teamLogic.actions.loadCurrentTeamSuccess(null)
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceContextLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(contextRequests).toBe(0)
        expect(memoryRequests).toBe(0)
        expect(logic.values.contextResolving).toBe(true)
        expect(logic.values.memoryResolving).toBe(true)

        teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
        await expectLogic(logic).toDispatchActions(['loadContextSuccess', 'loadMemorySuccess']).toFinishAllListeners()

        expect(contextRequests).toBe(1)
        expect(memoryRequests).toBe(1)
        expect(requestedMemoryParams).toEqual([{ limit: String(MEMORY_PAGE_SIZE), offset: '0' }])
        expect(logic.values.contextResolving).toBe(false)
        expect(logic.values.memoryResolving).toBe(false)
        expect(logic.values.context?.notebook_short_id).toBe('nb-checkout')
    })

    it.each([
        [
            '403 restricted notebook',
            403,
            {
                type: 'authentication_error',
                code: 'permission_denied',
                detail: 'You do not have access to this notebook.',
                attr: null,
            },
            'restricted',
            'You do not have access to this notebook.',
        ],
        [
            '500 server failure',
            500,
            {
                type: 'server_error',
                code: 'error',
                detail: 'Internal error while reading context.',
                attr: null,
            },
            'error',
            'Internal error while reading context.',
        ],
    ])('classifies context %s', async (_label, status, body, expectedKind, expectedMessage) => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/context/': () => [status, body],
                '/api/projects/:team_id/signals/spaces/:id/memory/': () => [200, makeMemoryPage([])],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceContextLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadContextFailure']).toFinishAllListeners()

        expect(logic.values.context).toBeNull()
        expect(logic.values.contextErrorKind).toBe(expectedKind)
        expect(logic.values.contextErrorMessage).toBe(expectedMessage)
        expect(logic.values.contextResolving).toBe(false)
    })

    it.each<['context' | 'memory' | 'both' | 'loadMoreMemory']>([
        ['context'],
        ['memory'],
        ['both'],
        ['loadMoreMemory'],
    ])('revalidates mounted spaceLogic when %s returns 404', async (failingRead) => {
        let spaceDeleted = false
        let spaceRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceRequests += 1
                    return spaceDeleted ? [404, { detail: 'Space not found.' }] : [200, makeSpace()]
                },
                '/api/projects/:team_id/signals/spaces/:id/context/': () =>
                    failingRead === 'context' || failingRead === 'both'
                        ? [404, { detail: 'Space not found.' }]
                        : [200, makeContext()],
                '/api/projects/:team_id/signals/spaces/:id/memory/': ({ request }) => {
                    const offset = new URL(request.url).searchParams.get('offset')
                    if (failingRead === 'loadMoreMemory') {
                        if (offset === '1') {
                            return [404, { detail: 'Space not found.' }]
                        }
                        return [
                            200,
                            makeMemoryPage([makeMemoryEntry({ key: 'learned:first' })], {
                                count: 2,
                                next: `/api/projects/997/signals/spaces/${SPACE_UUID}/memory/?limit=20&offset=1`,
                            }),
                        ]
                    }
                    return failingRead === 'memory' || failingRead === 'both'
                        ? [404, { detail: 'Space not found.' }]
                        : [200, makeMemoryPage([])]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        mountedSpaceLogic = spaceLogic({ spaceId: SPACE_UUID })
        mountedSpaceLogic.mount()
        await expectLogic(mountedSpaceLogic).toDispatchActions(['loadSpaceSuccess']).toFinishAllListeners()
        expect(spaceRequests).toBe(1)
        expect(mountedSpaceLogic.values.spaceMissing).toBe(false)

        spaceDeleted = true
        logic = spaceContextLogic({ spaceId: SPACE_UUID })
        logic.mount()
        if (failingRead === 'loadMoreMemory') {
            await expectLogic(logic).toDispatchActions(['loadMemorySuccess']).toFinishAllListeners()
            expect(spaceRequests).toBe(1)
            logic.actions.loadMoreMemory()
            await expectLogic(logic).toDispatchActions(['loadMoreMemoryFailure']).toFinishAllListeners()
        } else {
            await expectLogic(logic).toFinishAllListeners()
        }
        await expectLogic(mountedSpaceLogic).toDispatchActions(['loadSpaceFailure']).toFinishAllListeners()

        expect(spaceRequests).toBe(2)
        expect(mountedSpaceLogic.values.spaceMissing).toBe(true)
    })

    it('discards stale context and memory rejections from an earlier mount after a fresh mount succeeds', async () => {
        let contextCalls = 0
        let memoryCalls = 0
        let resolveStaleContext!: (response: [number, any]) => void
        let resolveStaleMemory!: (response: [number, any]) => void
        const staleContextPromise = new Promise<[number, any]>((resolve) => {
            resolveStaleContext = resolve
        })
        const staleMemoryPromise = new Promise<[number, any]>((resolve) => {
            resolveStaleMemory = resolve
        })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/context/': () => {
                    contextCalls += 1
                    return contextCalls === 1 ? staleContextPromise : [200, makeContext()]
                },
                '/api/projects/:team_id/signals/spaces/:id/memory/': () => {
                    memoryCalls += 1
                    return memoryCalls === 1
                        ? staleMemoryPromise
                        : [200, makeMemoryPage([makeMemoryEntry({ key: 'learned:fresh' })])]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const firstMount = spaceContextLogic({ spaceId: SPACE_UUID })
        const unmountFirst = firstMount.mount()
        await waitFor(() => {
            expect(contextCalls).toBe(1)
            expect(memoryCalls).toBe(1)
        })
        unmountFirst()

        logic = spaceContextLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadContextSuccess', 'loadMemorySuccess'])
        expect(logic.values.context?.notebook_short_id).toBe('nb-checkout')
        expect(logic.values.learnedEntries.map((entry) => entry.key)).toEqual(['learned:fresh'])

        resolveStaleContext([500, { detail: 'Stale context error' }])
        resolveStaleMemory([500, { detail: 'Stale memory error' }])
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.context?.notebook_short_id).toBe('nb-checkout')
        expect(logic.values.contextErrorKind).toBeNull()
        expect(logic.values.contextErrorMessage).toBeNull()
        expect(logic.values.learnedEntries.map((entry) => entry.key)).toEqual(['learned:fresh'])
        expect(logic.values.memoryError).toBeNull()
    })

    it('loads memory page by page, splits learned and scratchpad entries, deduplicates overlap, and starts with scratchpads collapsed', async () => {
        const page1Entries: SpaceMemoryEntryApi[] = [
            makeMemoryEntry({
                key: 'learned:retry-window',
                kind: SpaceMemoryKindEnumApi.Learned,
                scout_name: 'checkout-health-scout',
            }),
            makeMemoryEntry({
                key: 'scratch:funnel-baseline',
                content: 'Weekly checkout completion baseline is 67.4%.',
                kind: SpaceMemoryKindEnumApi.Other,
                scout_name: 'funnel-scout',
            }),
        ]
        const page2Entries: SpaceMemoryEntryApi[] = [
            makeMemoryEntry({
                key: 'scratch:funnel-baseline',
                content: 'Weekly checkout completion baseline is 67.4%.',
                kind: SpaceMemoryKindEnumApi.Other,
                scout_name: 'funnel-scout',
            }),
            makeMemoryEntry({
                key: 'learned:apple-pay-safari',
                content: 'Apple Pay button stays hidden in Safari private mode.',
                kind: SpaceMemoryKindEnumApi.Learned,
                scout_name: 'mobile-web-scout',
            }),
            makeMemoryEntry({
                key: 'scratch:error-budget',
                content: 'Payment API 5xx stayed under 0.1% this week.',
                kind: SpaceMemoryKindEnumApi.Other,
                scout_name: null,
            }),
        ]

        const requestedOffsets: Array<string | null> = []
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/context/': () => [200, makeContext({ updated_by: null })],
                '/api/projects/:team_id/signals/spaces/:id/memory/': ({ request }) => {
                    const url = new URL(request.url)
                    const offset = url.searchParams.get('offset')
                    requestedOffsets.push(offset)
                    if (offset === '2') {
                        return [
                            200,
                            makeMemoryPage(page2Entries, {
                                count: 4,
                                next: null,
                                previous: `/api/projects/997/signals/spaces/${SPACE_UUID}/memory/?limit=20&offset=0`,
                            }),
                        ]
                    }
                    return [
                        200,
                        makeMemoryPage(page1Entries, {
                            count: 4,
                            next: `/api/projects/997/signals/spaces/${SPACE_UUID}/memory/?limit=20&offset=2`,
                        }),
                    ]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceContextLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadMemorySuccess']).toFinishAllListeners()

        // Does not auto-load page 2 on mount.
        expect(requestedOffsets).toEqual(['0'])
        expect(logic.values.scratchpadsOpen).toBe(false)
        expect(logic.values.hasMoreMemory).toBe(true)
        expect(logic.values.memoryTotalCount).toBe(4)
        expect(logic.values.learnedEntries.map((entry) => entry.key)).toEqual(['learned:retry-window'])
        expect(logic.values.scratchpadEntries.map((entry) => entry.key)).toEqual(['scratch:funnel-baseline'])

        logic.actions.loadMoreMemory()
        await expectLogic(logic).toDispatchActions(['loadMoreMemorySuccess']).toFinishAllListeners()

        expect(requestedOffsets).toEqual(['0', '2'])
        expect(logic.values.hasMoreMemory).toBe(false)
        expect(logic.values.learnedEntries.map((entry) => entry.key)).toEqual([
            'learned:retry-window',
            'learned:apple-pay-safari',
        ])
        expect(logic.values.scratchpadEntries.map((entry) => entry.key)).toEqual([
            'scratch:funnel-baseline',
            'scratch:error-budget',
        ])

        // Extra loadMoreMemory call after the last page sends no request and sets no error.
        logic.actions.loadMoreMemory()
        await expectLogic(logic).toFinishAllListeners()
        expect(requestedOffsets).toEqual(['0', '2'])
        expect(logic.values.memoryLoadMoreError).toBeNull()
    })

    it.each<
        [string, [number, any], 'loadMoreMemorySuccess' | 'loadMoreMemoryFailure', string[], boolean, string | null]
    >([
        [
            'succeeds',
            [200, makeMemoryPage([makeMemoryEntry({ key: 'learned:second' })], { count: 2, next: null })],
            'loadMoreMemorySuccess',
            ['learned:first', 'learned:second'],
            false,
            null,
        ],
        [
            'fails',
            [500, { detail: 'Memory backend unavailable.' }],
            'loadMoreMemoryFailure',
            ['learned:first'],
            true,
            'Memory backend unavailable.',
        ],
    ])(
        'guards against duplicate loadMoreMemory dispatches without cancelling the active page when page 2 %s',
        async (_label, response, expectedAction, expectedKeys, expectedHasMore, expectedError) => {
            let page2Requests = 0
            let resolvePage2!: (response: [number, any]) => void
            const page2Promise = new Promise<[number, any]>((resolve) => {
                resolvePage2 = resolve
            })

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/context/': () => [200, makeContext()],
                    '/api/projects/:team_id/signals/spaces/:id/memory/': ({ request }) => {
                        const offset = new URL(request.url).searchParams.get('offset')
                        if (offset === '1') {
                            page2Requests += 1
                            return page2Promise
                        }
                        return [
                            200,
                            makeMemoryPage([makeMemoryEntry({ key: 'learned:first' })], {
                                count: 2,
                                next: `/api/projects/997/signals/spaces/${SPACE_UUID}/memory/?limit=20&offset=1`,
                            }),
                        ]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            logic = spaceContextLogic({ spaceId: SPACE_UUID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadMemorySuccess']).toFinishAllListeners()

            logic.actions.loadMoreMemory()
            logic.actions.loadMoreMemory()

            expect(logic.values.memoryLoadingMore).toBe(true)

            resolvePage2(response)
            await expectLogic(logic).toDispatchActions([expectedAction]).toFinishAllListeners()

            expect(page2Requests).toBe(1)
            expect(logic.values.memoryLoadingMore).toBe(false)
            expect(logic.values.memoryLoadMoreError).toBe(expectedError)
            expect(logic.values.learnedEntries.map((entry) => entry.key)).toEqual(expectedKeys)
            expect(logic.values.hasMoreMemory).toBe(expectedHasMore)
        }
    )

    it('renders context edit link, neutral editor label, safe memory content without raw HTML, and collapsible scratchpads', async () => {
        const captureSpy = jest.spyOn(posthog, 'capture')
        try {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
                    '/api/projects/:team_id/signals/spaces/:id/context/': () => [
                        200,
                        makeContext({ updated_by: null }),
                    ],
                    '/api/projects/:team_id/signals/spaces/:id/memory/': () => [
                        200,
                        makeMemoryPage([
                            makeMemoryEntry({
                                key: 'learned:xss-guard',
                                content: 'Do not run <script>window.__xss=1</script> as HTML.',
                                kind: SpaceMemoryKindEnumApi.Learned,
                            }),
                            makeMemoryEntry({
                                key: 'scratch:notes',
                                content: 'Scratchpad working note.',
                                kind: SpaceMemoryKindEnumApi.Other,
                                scout_name: 'funnel-scout',
                            }),
                        ]),
                    ],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            const { container } = render(
                <TooltipProvider>
                    <SpaceContextTab spaceId={SPACE_UUID} />
                </TooltipProvider>
            )

            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-context-document"]')).not.toBeNull()
                expect(container.querySelector('[data-attr="inbox-space-context-learned-list"]')).not.toBeNull()
            })

            const editLink = container.querySelector<HTMLAnchorElement>('[data-attr="inbox-space-context-edit"]')
            expect(editLink?.getAttribute('href')).toBe(
                `/project/${MOCK_DEFAULT_TEAM.id}${spaceNotebookUrl('nb-checkout')}`
            )
            expect(container.querySelector('[data-attr="inbox-space-context-meta"]')?.textContent).toContain(
                'Unknown editor'
            )

            fireEvent.click(editLink!, { ctrlKey: true })
            fireEvent.click(editLink!, { metaKey: true })
            expect(captureSpy.mock.calls.filter(([event]) => event === SPACE_CONTEXT_EVENTS.EDIT_OPENED)).toEqual([
                [
                    SPACE_CONTEXT_EVENTS.EDIT_OPENED,
                    { inbox_client: INBOX_CLIENT, space_id: SPACE_UUID, notebook_short_id: 'nb-checkout' },
                ],
                [
                    SPACE_CONTEXT_EVENTS.EDIT_OPENED,
                    { inbox_client: INBOX_CLIENT, space_id: SPACE_UUID, notebook_short_id: 'nb-checkout' },
                ],
            ])

            const learnedList = container.querySelector('[data-attr="inbox-space-context-learned-list"]')
            expect(learnedList?.textContent).toContain('Do not run')
            expect(learnedList?.textContent).toContain('as HTML.')
            expect(container.querySelector('script')).toBeNull()

            const toggle = container.querySelector<HTMLButtonElement>(
                '[data-attr="inbox-space-context-scratchpads-toggle"]'
            )
            expect(toggle?.getAttribute('aria-expanded')).toBe('false')
            expect(container.querySelector('[data-attr="inbox-space-context-scratchpads-list"]')).toBeNull()
            expect(container.textContent).not.toContain('Scratchpad working note.')

            fireEvent.click(toggle!)
            await waitFor(() => {
                expect(toggle?.getAttribute('aria-expanded')).toBe('true')
                const scratchpadsList = container.querySelector('[data-attr="inbox-space-context-scratchpads-list"]')
                expect(scratchpadsList).not.toBeNull()
                expect(scratchpadsList?.textContent).toContain('Scratchpad working note.')
            })
        } finally {
            captureSpy.mockRestore()
        }
    })

    it.each<[string, [number, any], string, boolean]>([
        ['empty document', [200, makeContext({ markdown: '' })], 'inbox-space-context-empty', true],
        ['error state', [500, { detail: 'Context backend down.' }], 'inbox-space-context-error', false],
    ])(
        'renders %s in a single frame without a wrapping card and captures modified clicks on its edit link',
        async (_label, contextResponse, expectedAttr, hasEditLink) => {
            const captureSpy = jest.spyOn(posthog, 'capture')
            try {
                useMocks({
                    get: {
                        '/api/projects/:team_id/signals/spaces/:id/context/': () => contextResponse,
                        '/api/projects/:team_id/signals/spaces/:id/memory/': () => [200, makeMemoryPage([])],
                    },
                })
                featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

                const { container } = render(
                    <TooltipProvider>
                        <SpaceContextTab spaceId={SPACE_UUID} />
                    </TooltipProvider>
                )

                const stateEl = await waitFor(() => {
                    const el = container.querySelector(`[data-attr="${expectedAttr}"]`)
                    expect(el).not.toBeNull()
                    return el!
                })
                expect(stateEl.getAttribute('data-slot')).toBe('empty')
                expect(stateEl.closest('[data-slot="card"]')).toBeNull()

                if (hasEditLink) {
                    const emptyEditLink = container.querySelector<HTMLAnchorElement>(
                        '[data-attr="inbox-space-context-empty-edit"]'
                    )
                    expect(emptyEditLink).not.toBeNull()
                    fireEvent.click(emptyEditLink!, { ctrlKey: true })
                    fireEvent.click(emptyEditLink!, { metaKey: true })
                    expect(
                        captureSpy.mock.calls.filter(([event]) => event === SPACE_CONTEXT_EVENTS.EDIT_OPENED)
                    ).toEqual([
                        [
                            SPACE_CONTEXT_EVENTS.EDIT_OPENED,
                            { inbox_client: INBOX_CLIENT, space_id: SPACE_UUID, notebook_short_id: 'nb-checkout' },
                        ],
                        [
                            SPACE_CONTEXT_EVENTS.EDIT_OPENED,
                            { inbox_client: INBOX_CLIENT, space_id: SPACE_UUID, notebook_short_id: 'nb-checkout' },
                        ],
                    ])
                }
            } finally {
                captureSpy.mockRestore()
            }
        }
    )

    it.each<[string, UserBasicApi | null | undefined, string]>([
        ['null user', null, 'Unknown editor'],
        ['undefined user', undefined, 'Unknown editor'],
        [
            'user with full name',
            {
                id: 1,
                uuid: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
                distinct_id: 'u1',
                first_name: 'Maya',
                last_name: 'Patel',
                email: 'maya@example.com',
                is_email_verified: true,
                type: UserTypeEnumApi.Human,
                hedgehog_config: null,
            },
            'Maya Patel',
        ],
        [
            'user with email only',
            {
                id: 2,
                uuid: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
                distinct_id: 'u2',
                first_name: '',
                last_name: '',
                email: 'alex@example.com',
                is_email_verified: true,
                type: UserTypeEnumApi.Human,
                hedgehog_config: null,
            },
            'alex@example.com',
        ],
    ])('formats context editor for %s', (_label, user, expected) => {
        expect(formatContextEditor(user)).toBe(expected)
    })

    it.each([
        ['learned:stripe-retries', SpaceMemoryKindEnumApi.Learned, 'stripe-retries'],
        ['learned:', SpaceMemoryKindEnumApi.Learned, 'learned:'],
        ['baseline:checkout-rate', SpaceMemoryKindEnumApi.Other, 'baseline:checkout-rate'],
    ])('formats memory key %s (%s) -> %s', (key, kind, expected) => {
        expect(formatMemoryKey(key, kind)).toBe(expected)
    })

    it.each([
        ['checkout-health-scout', 'checkout-health-scout'],
        ['   ', 'Unknown scout'],
        [null, 'Unknown scout'],
    ])('formats scout name %o -> %s', (scoutName, expected) => {
        expect(formatScoutName(scoutName)).toBe(expected)
    })

    it.each([
        [
            'learned',
            'inbox-space-context-learned-load-more',
            'inbox-space-context-learned-section',
            'inbox-space-context-scratchpads-section',
        ],
        [
            'scratchpads',
            'inbox-space-context-scratchpads-load-more',
            'inbox-space-context-scratchpads-section',
            'inbox-space-context-learned-section',
        ],
    ])(
        'renders a failed memory Load more alert only in the %s list when both lists are open',
        async (_section, buttonAttr, expectedSectionAttr, otherSectionAttr) => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/context/': () => [200, makeContext()],
                    '/api/projects/:team_id/signals/spaces/:id/memory/': ({ request }) => {
                        const offset = new URL(request.url).searchParams.get('offset')
                        if (offset === '2') {
                            return [500, { detail: 'Could not load next memory page.' }]
                        }
                        return [
                            200,
                            makeMemoryPage(
                                [
                                    makeMemoryEntry({ key: 'learned:first', kind: SpaceMemoryKindEnumApi.Learned }),
                                    makeMemoryEntry({ key: 'scratch:first', kind: SpaceMemoryKindEnumApi.Other }),
                                ],
                                {
                                    count: 4,
                                    next: `/api/projects/997/signals/spaces/${SPACE_UUID}/memory/?limit=20&offset=2`,
                                }
                            ),
                        ]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            const { container } = render(
                <TooltipProvider>
                    <SpaceContextTab spaceId={SPACE_UUID} />
                </TooltipProvider>
            )

            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-context-learned-list"]')).not.toBeNull()
            })

            fireEvent.click(
                container.querySelector('[data-attr="inbox-space-context-scratchpads-toggle"]') as HTMLButtonElement
            )
            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-context-scratchpads-list"]')).not.toBeNull()
            })

            fireEvent.click(container.querySelector(`[data-attr="${buttonAttr}"]`) as HTMLButtonElement)
            await waitFor(() => {
                expect(
                    container.querySelectorAll('[data-attr="inbox-space-context-memory-load-more-error"]')
                ).toHaveLength(1)
            })

            const expectedSection = container.querySelector(`[data-attr="${expectedSectionAttr}"]`)
            const otherSection = container.querySelector(`[data-attr="${otherSectionAttr}"]`)
            expect(
                expectedSection?.querySelector('[data-attr="inbox-space-context-memory-load-more-error"]')?.textContent
            ).toContain('Could not load next memory page.')
            expect(otherSection?.querySelector('[data-attr="inbox-space-context-memory-load-more-error"]')).toBeNull()
        }
    )

    it('renders the memory refresh error inline when a reload fails while rows are on screen without a global toast', async () => {
        const toastSpy = jest.spyOn(lemonToast, 'error').mockReturnValue('')
        let memoryCalls = 0
        try {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/context/': () => [200, makeContext()],
                    '/api/projects/:team_id/signals/spaces/:id/memory/': () => {
                        memoryCalls += 1
                        if (memoryCalls === 1) {
                            return [200, makeMemoryPage([makeMemoryEntry({ key: 'learned:first' })])]
                        }
                        return [500, { detail: 'Memory refresh failed.' }]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            const { container } = render(
                <TooltipProvider>
                    <SpaceContextTab spaceId={SPACE_UUID} />
                </TooltipProvider>
            )
            logic = spaceContextLogic({ spaceId: SPACE_UUID })

            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-context-learned-list"]')).not.toBeNull()
            })

            logic.actions.loadMemory()
            await expectLogic(logic).toDispatchActions(['loadMemoryFailure']).toFinishAllListeners()

            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-context-memory-refresh-error"]')).not.toBeNull()
            })
            expect(container.querySelector('[data-attr="inbox-space-context-learned-list"]')).not.toBeNull()
            expect(toastSpy).not.toHaveBeenCalled()
        } finally {
            toastSpy.mockRestore()
        }
    })

    it.each([
        [null, 20, 0, null],
        ['/api/projects/1/signals/spaces/id/memory/?limit=20&offset=20', 20, 0, { limit: 20, offset: 20 }],
        ['/api/projects/1/signals/spaces/id/memory/?limit=20&offset=0', 20, 0, null],
        ['/api/projects/1/signals/spaces/id/memory/?limit=10&offset=10', 20, 20, null],
    ])('parses next memory page URL %o with previous offset %d', (next, fallback, previous, expected) => {
        expect(parseMemoryNextPageParams(next, fallback, previous)).toEqual(expected)
    })
})
