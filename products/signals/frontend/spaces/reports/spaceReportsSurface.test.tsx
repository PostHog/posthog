import { MOCK_DEFAULT_TEAM } from '~/lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { TooltipProvider } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { type SpaceApi, SpaceSetupStatusEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { QuillReportRow } from '../../inbox/components/cards/QuillReportRow'
import { ScoutReportCard } from '../../inbox/components/config/scouts/ScoutReportCard'
import { QuillReportFactActions } from '../../inbox/components/detail/QuillReportFactActions'
import { QuillInboxFilterChips } from '../../inbox/components/shell/QuillInboxFilterChips'
import { QuillInboxFilterMenu } from '../../inbox/components/shell/QuillInboxFilterMenu'
import { inboxBulkActionsLogic } from '../../inbox/logics/inboxBulkActionsLogic'
import { inboxFiltersLogic } from '../../inbox/logics/inboxFiltersLogic'
import { reportListLogic } from '../../inbox/logics/reportListLogic'
import { type SignalReport, SignalReportStatus } from '../../inbox/types'
import { inboxReportDetailUrl } from '../../inbox/utils/inboxReportUrls'
import { spaceOverviewLogic } from '../overview/spaceOverviewLogic'
import { spaceLogic } from '../spaceLogic'
import { spacesListLogic } from '../spacesListLogic'
import { inboxSpaceUrl } from '../spaceUrls'
import { spaceReportsListLogicProps } from './reportSpaceIds'
import { ReportSpacesDialog } from './ReportSpacesDialog'
import { openReportSpacesDialog, reportSpacesDialogLogic } from './reportSpacesDialogLogic'
import { SpaceReportsTab } from './SpaceReportsTab'

const SPACE_A = '11111111-1111-4111-8111-111111111111'
const SPACE_B = '22222222-2222-4222-8222-222222222222'
const REPORT_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'

const FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

const FLAGS_OFF = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
}

function makeSpace(id: string, name: string): SpaceApi {
    return {
        id,
        name,
        description: `${name} description`,
        collection_id: `col-${id}`,
        collection_path: name,
        context_notebook_short_id: `nb-${id}`,
        goals: [],
        counts: { open_reports: 2, scouts: 1, open_specs: 0 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
    }
}

function makeReport(spaceIds: string[] = [SPACE_A]): SignalReport {
    return {
        id: REPORT_ID,
        title: 'Payment retry hangs on Safari',
        summary: 'Checkout spinner never resolves.',
        status: SignalReportStatus.READY,
        total_weight: 5,
        signal_count: 4,
        artefact_count: 1,
        is_suggested_reviewer: false,
        priority: 'P1',
        source_products: ['error_tracking'],
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T12:00:00Z',
        space_ids: spaceIds,
    } as SignalReport
}

const IDLE_CLAIM = {
    holder: null,
    ownerKind: 'none' as const,
    ownerLabel: 'Unclaimed',
    claimedAt: null,
    canClaim: false,
    canUnclaim: false,
    canTakeOver: false,
    saving: false,
    claim: jest.fn(),
    unclaim: jest.fn(),
    takeOver: jest.fn(),
    dialog: null,
}

const DEFAULT_ROW_DISPLAY = {
    timestampField: 'updated_at' as const,
    rankingSortField: null,
    rankingPill: false,
    personalSort: false,
    hideOwnClaim: false,
    showTags: false,
    linkStrips: false,
}

describe('spaces reports surfaces', () => {
    const originalPointerEvent = window.PointerEvent

    beforeEach(() => {
        window.PointerEvent ??= window.MouseEvent as unknown as typeof PointerEvent
        localStorage.clear()
        initKeaTests()
        featureFlagLogic.mount()
    })

    afterEach(() => {
        cleanup()
        window.PointerEvent = originalPointerEvent
    })

    it.each<[string, Record<string, boolean | string>, boolean]>([
        ['flag is off', FLAGS_OFF, true],
        ['team is unknown', FLAGS_ON, false],
    ])(
        'renders no Space entry in QuillInboxFilterMenu and sends no spaces request when %s',
        async (_label, flags, hasTeam) => {
            let spacesRequests = 0
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/available_reviewers': {},
                    '/api/projects/:team_id/signals/source_configs': { results: [] },
                    '/api/projects/:team_id/signals/scout/configs': [],
                    '/api/projects/:team_id/signals/spaces/': () => {
                        spacesRequests += 1
                        return [
                            200,
                            { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A, 'Checkout')] },
                        ]
                    },
                    '/api/projects/:team_id/signals/spaces/setup/': () => {
                        spacesRequests += 1
                        return [200, { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null }]
                    },
                },
            })
            if (!hasTeam) {
                teamLogic.actions.loadCurrentTeamSuccess(null)
            }
            featureFlagLogic.actions.setFeatureFlags([], flags)

            const { container } = render(
                <TooltipProvider>
                    <QuillInboxFilterMenu />
                </TooltipProvider>
            )

            const trigger = container.querySelector<HTMLButtonElement>('[data-attr="inbox-filter-menu"]')
            expect(trigger).not.toBeNull()
            fireEvent.click(trigger!)

            await waitFor(() => {
                expect(document.body.querySelector('[data-attr="inbox-sort"]')).toBeInTheDocument()
            })

            expect(document.body.querySelector('[data-attr="inbox-space-filter"]')).not.toBeInTheDocument()
            expect(spacesRequests).toBe(0)
            if (!hasTeam) {
                teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
            }
        }
    )

    it('renders the Space entry in QuillInboxFilterMenu when flag is on', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/source_configs': { results: [] },
                '/api/projects/:team_id/signals/scout/configs': [],
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    {
                        count: 2,
                        next: null,
                        previous: null,
                        results: [makeSpace(SPACE_A, 'Checkout'), makeSpace(SPACE_B, 'Billing')],
                    },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const { container } = render(
            <TooltipProvider>
                <QuillInboxFilterMenu />
            </TooltipProvider>
        )

        const trigger = container.querySelector<HTMLButtonElement>('[data-attr="inbox-filter-menu"]')
        fireEvent.click(trigger!)

        await waitFor(() => {
            expect(document.body.querySelector('[data-attr="inbox-space-filter"]')).toBeInTheDocument()
        })
        expect(document.body.querySelector('[data-attr="inbox-space-filter"]')).toHaveTextContent('Space')
        expect(document.body.querySelector('[data-attr="inbox-space-filter"]')).toHaveTextContent('All spaces')
    })

    it('renders no space chip and sends no spaces request when flag is off even if URL carries space_id', async () => {
        let spacesRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/spaces/': () => {
                    spacesRequests += 1
                    return [200, { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A, 'Checkout')] }]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_OFF)
        const filters = inboxFiltersLogic()
        filters.mount()
        router.actions.push(urls.inbox('reports'), { space_id: SPACE_A })
        await expectLogic(filters).toFinishAllListeners()

        const { container } = render(
            <TooltipProvider>
                <QuillInboxFilterChips />
            </TooltipProvider>
        )

        expect(container.querySelector('[data-attr="inbox-filter-chip-space"]')).not.toBeInTheDocument()
        expect(spacesRequests).toBe(0)
        filters.unmount()
    })

    it('renders the space chip with truncation for a 100-character space name and clears space_id when removed', async () => {
        const longName =
            'Checkout and global payment settlement reliability workflow for enterprise subscriptions 2026-123456'
        expect(longName.length).toBe(100)
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A, longName)] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)
        const filters = inboxFiltersLogic()
        filters.mount()
        router.actions.push(urls.inbox('reports'), { space_id: SPACE_A })
        await expectLogic(filters).toFinishAllListeners()

        const { container } = render(
            <TooltipProvider>
                <QuillInboxFilterChips />
            </TooltipProvider>
        )

        const chip = await waitFor(() => {
            const el = container.querySelector<HTMLElement>('[data-attr="inbox-filter-chip-space"]')
            if (!el || !el.textContent?.includes(longName)) {
                throw new Error('Space chip not rendered with long space name yet')
            }
            return el
        })

        expect(chip).toHaveClass('max-w-full', 'min-w-0', 'shrink', 'overflow-hidden')
        const label = chip.querySelector('span')
        expect(label).toHaveClass('min-w-0', 'truncate')

        const removeBtn = container.querySelector<HTMLButtonElement>('[data-attr="inbox-filter-chip-remove-space"]')
        expect(removeBtn).toHaveClass('shrink-0')
        fireEvent.click(removeBtn!)
        await expectLogic(filters).toFinishAllListeners()

        expect(filters.values.activeSpaceId).toBeNull()
        expect(router.values.searchParams.space_id).toBeUndefined()
        filters.unmount()
    })

    it('omits "Add to space…" on QuillReportRow when flag is off and shows it when flag is on', () => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': { count: 0, next: null, previous: null, results: [] },
            },
        })

        featureFlagLogic.actions.setFeatureFlags([], FLAGS_OFF)
        const offRender = render(
            <TooltipProvider>
                <ul>
                    <QuillReportRow report={makeReport()} sectionKey="needs-decision" {...DEFAULT_ROW_DISPLAY} />
                </ul>
            </TooltipProvider>
        )
        expect(offRender.container.querySelector('[data-attr="inbox-report-row-add-to-space"]')).not.toBeInTheDocument()
        offRender.unmount()

        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)
        const onRender = render(
            <TooltipProvider>
                <ul>
                    <QuillReportRow report={makeReport()} sectionKey="needs-decision" {...DEFAULT_ROW_DISPLAY} />
                </ul>
            </TooltipProvider>
        )
        const addBtn = onRender.container.querySelector<HTMLButtonElement>(
            '[data-attr="inbox-report-row-add-to-space"]'
        )
        expect(addBtn).toBeInTheDocument()
        expect(addBtn).toHaveTextContent('Add to space…')

        // Ordinary Inbox row links stay plain report URLs with no `back` param.
        const rowLink = onRender.container.querySelector<HTMLAnchorElement>('[data-attr="inbox-report-row-link"]')
        expect(rowLink?.getAttribute('href')).toBe(`/project/997${urls.inboxReport('reports', REPORT_ID)}`)

        expect(
            onRender.container.querySelector('[data-attr="inbox-report-row-remove-from-space"]')
        ).not.toBeInTheDocument()
        fireEvent.click(addBtn!)
        expect(reportSpacesDialogLogic.findMounted()?.values.isOpen).toBe(true)
        expect(reportSpacesDialogLogic.findMounted()?.values.openSurface).toBe('inbox_row')
        onRender.unmount()
        reportSpacesDialogLogic.findMounted()?.unmount()
    })

    it('omits "Add to space…" on QuillReportFactActions when flag is off and opens the dialog when flag is on', async () => {
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_OFF)
        const offRender = render(
            <TooltipProvider>
                <QuillReportFactActions report={makeReport()} claim={IDLE_CLAIM} actions={[]} />
            </TooltipProvider>
        )
        expect(offRender.container.querySelector('[data-attr="inbox-report-more-actions"]')).not.toBeInTheDocument()
        offRender.unmount()

        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)
        const onRender = render(
            <TooltipProvider>
                <QuillReportFactActions report={makeReport()} claim={IDLE_CLAIM} actions={[]} />
            </TooltipProvider>
        )
        const moreBtn = onRender.container.querySelector<HTMLButtonElement>('[data-attr="inbox-report-more-actions"]')
        expect(moreBtn).toBeInTheDocument()
        fireEvent.click(moreBtn!)

        const addItem = await waitFor(() => {
            const el = document.body.querySelector<HTMLElement>('[data-attr="inbox-report-action-add-to-space"]')
            if (!el) {
                throw new Error('Add to space menu item not visible')
            }
            return el
        })
        expect(addItem).toHaveTextContent('Add to space…')
        fireEvent.click(addItem)

        expect(reportSpacesDialogLogic.findMounted()?.values.isOpen).toBe(true)
        expect(reportSpacesDialogLogic.findMounted()?.values.openSurface).toBe('report_page')
        onRender.unmount()
        reportSpacesDialogLogic.findMounted()?.unmount()
    })

    it('renders nothing and sends no report request in SpaceReportsTab when flag is off', () => {
        let reportRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/': () => {
                    reportRequests += 1
                    return [200, { count: 1, next: null, previous: null, results: [makeReport()] }]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_OFF)

        const { container } = render(
            <TooltipProvider>
                <SpaceReportsTab spaceId={SPACE_A} />
            </TooltipProvider>
        )

        expect(container.firstChild).toBeNull()
        expect(reportRequests).toBe(0)
    })

    it('renders QuillReportRow with full Inbox actions plus Remove from this space, space back link, and a visible menu at 360px', async () => {
        const requestedUrls: string[] = []
        const deleted: Array<{ spaceId: string; reportId: string }> = []
        const originalInnerWidth = window.innerWidth
        let removedFromServer = false

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': ({ request }) => {
                    requestedUrls.push(request.url)
                    const results = removedFromServer ? [] : [makeReport([SPACE_A])]
                    return [200, { count: results.length, next: null, previous: null, results }]
                },
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': ({ params }) => {
                    deleted.push({ spaceId: String(params.id), reportId: String(params.report_id) })
                    removedFromServer = true
                    return [204, null]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)
        Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 360 })
        window.dispatchEvent(new Event('resize'))

        try {
            const { container } = render(
                <TooltipProvider>
                    <SpaceReportsTab spaceId={SPACE_A} />
                </TooltipProvider>
            )

            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-report-row"]')).toBeInTheDocument()
            })

            expect(requestedUrls.length).toBe(1)
            expect(new URL(requestedUrls[0]).searchParams.get('space_id')).toBe(SPACE_A)

            // Rows on the space tab link back to that space's Reports URL through `back`.
            const rowLink = container.querySelector<HTMLAnchorElement>('[data-attr="inbox-report-row-link"]')
            expect(rowLink?.getAttribute('href')).toBe(
                `/project/997${inboxReportDetailUrl(REPORT_ID, inboxSpaceUrl(SPACE_A, 'reports'))}`
            )

            // At 360px without hover, QuillReportRow renders the visible overflow menu button.
            const menuBtn = container.querySelector<HTMLButtonElement>('[data-attr="inbox-report-row-more"]')
            expect(menuBtn).toBeInTheDocument()
            fireEvent.click(menuBtn!)

            const removeItem = await waitFor(() => {
                const el = document.body.querySelector<HTMLElement>('[data-attr="inbox-report-row-remove-from-space"]')
                if (!el) {
                    throw new Error('Remove from this space menu item not visible')
                }
                return el
            })
            expect(document.body.querySelector('[data-attr="inbox-report-row-claim"]')).toHaveTextContent('Claim')
            expect(document.body.querySelector('[data-attr="inbox-report-row-dismiss"]')).toHaveTextContent('Dismiss')
            expect(document.body.querySelector('[data-attr="inbox-report-row-add-to-space"]')).toHaveTextContent(
                'Add to space…'
            )
            expect(removeItem).toHaveTextContent('Remove from this space')
            fireEvent.click(removeItem)

            await waitFor(() => {
                expect(deleted).toEqual([{ spaceId: SPACE_A, reportId: REPORT_ID }])
                expect(container.querySelector('[data-attr="inbox-space-reports-empty"]')).toBeInTheDocument()
            })
        } finally {
            Object.defineProperty(window, 'innerWidth', {
                configurable: true,
                writable: true,
                value: originalInnerWidth,
            })
            window.dispatchEvent(new Event('resize'))
        }
    })

    it('keeps the membership dialog mounted with the error and retry path when removing the last row from a space tab', async () => {
        let postAttempts = 0
        let deleteAttempts = 0
        let removedFromSpaceA = false

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': () => {
                    const results = removedFromSpaceA ? [] : [makeReport([SPACE_A])]
                    return [200, { count: results.length, next: null, previous: null, results }]
                },
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    {
                        count: 2,
                        next: null,
                        previous: null,
                        results: [makeSpace(SPACE_A, 'Checkout'), makeSpace(SPACE_B, 'Billing')],
                    },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': ({ params }) => [
                    200,
                    makeSpace(String(params.id), params.id === SPACE_A ? 'Checkout' : 'Billing'),
                ],
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => {
                    postAttempts += 1
                    if (postAttempts === 1) {
                        return [500, { detail: 'Billing space write failed' }]
                    }
                    return [200, makeSpace(SPACE_B, 'Billing')]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => {
                    deleteAttempts += 1
                    removedFromSpaceA = true
                    return [204, null]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const { container } = render(
            <TooltipProvider>
                <SpaceReportsTab spaceId={SPACE_A} />
            </TooltipProvider>
        )

        const addBtn = await waitFor(() => {
            const el = container.querySelector<HTMLButtonElement>('[data-attr="inbox-report-row-add-to-space"]')
            if (!el) {
                throw new Error('Add to space action not rendered yet')
            }
            return el
        })
        fireEvent.click(addBtn)

        await waitFor(() => {
            expect(
                document.body.querySelector(`[data-attr="inbox-report-spaces-option"][data-space-id="${SPACE_B}"]`)
            ).toBeInTheDocument()
        })

        // Uncheck current space (SPACE_A) and check another space (SPACE_B).
        const checkboxA = document.body.querySelector<HTMLElement>(
            `[data-attr="inbox-report-spaces-option"][data-space-id="${SPACE_A}"] [data-attr="inbox-report-spaces-checkbox"]`
        )
        const checkboxB = document.body.querySelector<HTMLElement>(
            `[data-attr="inbox-report-spaces-option"][data-space-id="${SPACE_B}"] [data-attr="inbox-report-spaces-checkbox"]`
        )
        fireEvent.click(checkboxA!)
        fireEvent.click(checkboxB!)

        const saveBtn = document.body.querySelector<HTMLButtonElement>('[data-attr="inbox-report-spaces-save"]')
        fireEvent.click(saveBtn!)

        // Last row disappears and empty state shows behind the dialog, but the dialog stays mounted with the error.
        await waitFor(() => {
            expect(container.querySelector('[data-attr="inbox-space-reports-empty"]')).toBeInTheDocument()
            expect(document.body.querySelector('[data-attr="inbox-report-spaces-dialog"]')).toBeInTheDocument()
            expect(document.body.querySelector('[data-attr="inbox-report-spaces-error"]')).toHaveTextContent(
                'Billing space write failed'
            )
        })
        expect(deleteAttempts).toBe(1)
        expect(postAttempts).toBe(1)

        // Retry from the still-mounted dialog succeeds without replaying the committed DELETE.
        fireEvent.click(document.body.querySelector<HTMLButtonElement>('[data-attr="inbox-report-spaces-save"]')!)
        await waitFor(() => {
            expect(document.body.querySelector('[data-attr="inbox-report-spaces-dialog"]')).not.toBeInTheDocument()
        })
        expect(deleteAttempts).toBe(1)
        expect(postAttempts).toBe(2)
    })

    it('reloads offset 0 after membership removal, paginates offset 1 via Load more, and auto-fetches when local row removal empties a paginated list', async () => {
        const SECOND_REPORT_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        const THIRD_REPORT_ID = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
        const FOURTH_REPORT_ID = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
        const requestedOffsets: number[] = []
        let serverStage: 'initial' | 'after_space_remove' | 'after_local_remove' = 'initial'

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': ({ request }) => {
                    const offset = Number(new URL(request.url).searchParams.get('offset') ?? '0')
                    requestedOffsets.push(offset)
                    if (offset === 0) {
                        if (serverStage === 'initial') {
                            return [
                                200,
                                {
                                    count: 3,
                                    next: `http://localhost/api/projects/99/signals/reports/?offset=1&limit=50&space_id=${SPACE_A}`,
                                    previous: null,
                                    results: [makeReport([SPACE_A])],
                                },
                            ]
                        }
                        if (serverStage === 'after_space_remove') {
                            return [
                                200,
                                {
                                    count: 2,
                                    next: `http://localhost/api/projects/99/signals/reports/?offset=1&limit=50&space_id=${SPACE_A}`,
                                    previous: null,
                                    results: [
                                        {
                                            ...makeReport([SPACE_A]),
                                            id: SECOND_REPORT_ID,
                                            title: 'Second report reloaded on first page',
                                        },
                                    ],
                                },
                            ]
                        }
                        return [
                            200,
                            {
                                count: 1,
                                next: null,
                                previous: null,
                                results: [
                                    {
                                        ...makeReport([SPACE_A]),
                                        id: FOURTH_REPORT_ID,
                                        title: 'Fourth report fetched after empty page',
                                    },
                                ],
                            },
                        ]
                    }
                    if (offset === 1) {
                        return [
                            200,
                            {
                                count: 3,
                                next: `http://localhost/api/projects/99/signals/reports/?offset=2&limit=50&space_id=${SPACE_A}`,
                                previous: null,
                                results: [
                                    {
                                        ...makeReport([SPACE_A]),
                                        id: THIRD_REPORT_ID,
                                        title: 'Third report loaded via next page',
                                    },
                                ],
                            },
                        ]
                    }
                    return [200, { count: 0, next: null, previous: null, results: [] }]
                },
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => {
                    serverStage = 'after_space_remove'
                    return [204, null]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const { container } = render(
            <TooltipProvider>
                <SpaceReportsTab spaceId={SPACE_A} />
            </TooltipProvider>
        )

        const removeBtn = await waitFor(() => {
            const el = container.querySelector<HTMLButtonElement>('[data-attr="inbox-report-row-remove-from-space"]')
            if (!el) {
                throw new Error('Remove from this space button not rendered yet')
            }
            return el
        })

        // Direct space removal reloads from offset 0 so the remaining report moves into page 1.
        fireEvent.click(removeBtn)

        await waitFor(() => {
            expect(container.querySelector('[data-attr="inbox-report-row"]')).toHaveTextContent(
                'Second report reloaded on first page'
            )
        })
        expect(container.querySelector('[data-attr="inbox-space-reports-empty"]')).not.toBeInTheDocument()
        expect(requestedOffsets).toEqual([0, 0])

        // Clicking Load more requests offset 1 and appends the next page.
        const loadMoreBtn = container.querySelector<HTMLButtonElement>('[data-attr="inbox-space-reports-load-more"]')
        expect(loadMoreBtn).toBeInTheDocument()
        fireEvent.click(loadMoreBtn!)

        await waitFor(() => {
            expect(container.querySelectorAll('[data-attr="inbox-report-row"]')).toHaveLength(2)
        })
        expect(container.textContent).toContain('Third report loaded via next page')
        expect(requestedOffsets).toEqual([0, 0, 1])

        // Dropping all loaded rows locally while hasMore is true triggers the tab's automatic loadMore().
        serverStage = 'after_local_remove'
        const listLogic = reportListLogic.findMounted(spaceReportsListLogicProps(SPACE_A))!
        expect(listLogic.values.hasMore).toBe(true)
        await expectLogic(listLogic, () => {
            listLogic.actions.removeReport(SECOND_REPORT_ID)
            listLogic.actions.removeReport(THIRD_REPORT_ID)
        }).toDispatchActions(['loadMoreReportsSuccess'])

        await waitFor(() => {
            expect(container.querySelector('[data-attr="inbox-report-row"]')).toHaveTextContent(
                'Fourth report fetched after empty page'
            )
        })
        expect(requestedOffsets).toEqual([0, 0, 1, 0])
    })

    it.each([
        ['the last report', 1],
        ['one of two reports', 2],
    ])(
        'drops a removed report immediately and shows an error with retry instead of the old page when the reload after removing %s fails',
        async (_label, initialCount) => {
            const SECOND_REPORT_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
            let listCalls = 0

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/available_reviewers': {},
                    '/api/projects/:team_id/signals/reports/': () => {
                        listCalls += 1
                        if (listCalls === 1) {
                            const rows =
                                initialCount === 1
                                    ? [makeReport([SPACE_A])]
                                    : [
                                          makeReport([SPACE_A]),
                                          {
                                              ...makeReport([SPACE_A]),
                                              id: SECOND_REPORT_ID,
                                              title: 'Remaining report in space',
                                          },
                                      ]
                            return [200, { count: rows.length, next: null, previous: null, results: rows }]
                        }
                        if (listCalls === 2) {
                            return [500, { detail: 'Reload failed' }]
                        }
                        const afterRows =
                            initialCount === 1
                                ? []
                                : [
                                      {
                                          ...makeReport([SPACE_A]),
                                          id: SECOND_REPORT_ID,
                                          title: 'Remaining report in space',
                                      },
                                  ]
                        return [200, { count: afterRows.length, next: null, previous: null, results: afterRows }]
                    },
                },
                post: {
                    '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
                },
                delete: {
                    '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => [204, null],
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

            const { container } = render(
                <TooltipProvider>
                    <SpaceReportsTab spaceId={SPACE_A} />
                </TooltipProvider>
            )

            const removeBtn = await waitFor(() => {
                const el = container.querySelector<HTMLButtonElement>(
                    '[data-attr="inbox-report-row-remove-from-space"]'
                )
                if (!el) {
                    throw new Error('Remove from this space button not rendered yet')
                }
                return el
            })

            fireEvent.click(removeBtn)

            // The reload failed: error + retry show, and neither the removed row nor the old page is shown.
            await waitFor(() => {
                expect(container.querySelector('[data-attr="inbox-space-reports-error"]')).toBeInTheDocument()
                expect(container.querySelector('[data-attr="inbox-space-reports-retry"]')).toBeInTheDocument()
            })
            expect(container.querySelector('[data-attr="inbox-report-row"]')).not.toBeInTheDocument()
            expect(container.textContent).not.toContain('1 report')
            expect(container.textContent).not.toContain('2 reports')

            // Retrying loads the updated list cleanly.
            fireEvent.click(container.querySelector<HTMLButtonElement>('[data-attr="inbox-space-reports-retry"]')!)
            if (initialCount === 1) {
                await waitFor(() => {
                    expect(container.querySelector('[data-attr="inbox-space-reports-empty"]')).toBeInTheDocument()
                })
            } else {
                await waitFor(() => {
                    expect(container.querySelectorAll('[data-attr="inbox-report-row"]')).toHaveLength(1)
                    expect(container.querySelector('[data-attr="inbox-report-row"]')).toHaveTextContent(
                        'Remaining report in space'
                    )
                })
            }
        }
    )

    it('preserves ScoutReportCard back= link parity with space_id intact when the spaces flag is off', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/scout/configs': [],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_OFF)
        const filters = inboxFiltersLogic()
        filters.mount()
        filters.actions.setPriorityFilter(['P0'])
        await expectLogic(filters).toFinishAllListeners()

        router.actions.push(urls.inbox('scouts'), { space_id: SPACE_A })
        await expectLogic(filters).toFinishAllListeners()

        const { container } = render(
            <TooltipProvider>
                <ScoutReportCard report={makeReport([SPACE_A])} action="authored" />
            </TooltipProvider>
        )

        const link = container.querySelector<HTMLAnchorElement>('a')
        expect(link?.getAttribute('href')).toBe(
            `/project/997${inboxReportDetailUrl(REPORT_ID, `/inbox/scouts?space_id=${SPACE_A}&scope=entire-project&priority=P0`)}`
        )
        filters.unmount()
    })

    it('allows cancelling ReportSpacesDialog while a save is pending, disables that report’s space controls until it settles, and allows saving another report', async () => {
        const REPORT_B_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        let resolveFirstPost: ((value: [number, any]) => void) | null = null
        const postedReportIds: string[] = []
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [makeReport([SPACE_A])] },
                ],
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    {
                        count: 2,
                        next: null,
                        previous: null,
                        results: [makeSpace(SPACE_A, 'Checkout'), makeSpace(SPACE_B, 'Billing')],
                    },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace(SPACE_B, 'Billing')],
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
                '/api/projects/:team_id/signals/spaces/:id/reports/': async ({ request }) => {
                    const body = (await request.json()) as { report_ids: string[] }
                    postedReportIds.push(...body.report_ids)
                    if (postedReportIds.length === 1) {
                        return new Promise((resolve) => {
                            resolveFirstPost = resolve
                        })
                    }
                    return [200, makeSpace(SPACE_B, 'Billing')]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const { container } = render(
            <TooltipProvider>
                <SpaceReportsTab spaceId={SPACE_A} />
            </TooltipProvider>
        )

        const addBtn = await waitFor(() => {
            const el = container.querySelector<HTMLButtonElement>('[data-attr="inbox-report-row-add-to-space"]')
            if (!el) {
                throw new Error('Add to space button not rendered yet')
            }
            return el
        })
        fireEvent.click(addBtn)

        const checkboxB = await waitFor(() => {
            const el = document.body.querySelector<HTMLElement>(
                `[data-attr="inbox-report-spaces-option"][data-space-id="${SPACE_B}"] [data-attr="inbox-report-spaces-checkbox"]`
            )
            if (!el) {
                throw new Error('Billing checkbox not rendered yet')
            }
            return el
        })
        fireEvent.click(checkboxB)
        fireEvent.click(document.body.querySelector<HTMLButtonElement>('[data-attr="inbox-report-spaces-save"]')!)

        await waitFor(() => {
            expect(reportSpacesDialogLogic.findMounted()?.values.saving).toBe(true)
            expect(resolveFirstPost).not.toBeNull()
        })

        // Cancel stays enabled during a pending save and closes the dialog.
        const cancelBtn = document.body.querySelector<HTMLButtonElement>('[data-attr="inbox-report-spaces-cancel"]')!
        expect(cancelBtn).not.toBeDisabled()
        fireEvent.click(cancelBtn)

        await waitFor(() => {
            expect(document.body.querySelector('[data-attr="inbox-report-spaces-dialog"]')).not.toBeInTheDocument()
        })

        // While report A's save is still pending, both space actions on report A are disabled with a reason.
        const rowAddBtn = container.querySelector<HTMLButtonElement>('[data-attr="inbox-report-row-add-to-space"]')!
        const rowRemoveBtn = container.querySelector<HTMLButtonElement>(
            '[data-attr="inbox-report-row-remove-from-space"]'
        )!
        expect(rowAddBtn).toHaveAttribute('aria-disabled', 'true')
        expect(rowRemoveBtn).toHaveAttribute('aria-disabled', 'true')

        // A different report can still open and save while report A's write is in flight.
        openReportSpacesDialog({ ...makeReport([SPACE_A]), id: REPORT_B_ID }, 'space_row')
        const checkboxBForReportB = await waitFor(() => {
            const el = document.body.querySelector<HTMLElement>(
                `[data-attr="inbox-report-spaces-option"][data-space-id="${SPACE_B}"] [data-attr="inbox-report-spaces-checkbox"]`
            )
            if (!el) {
                throw new Error('Billing checkbox not rendered for second report')
            }
            return el
        })
        fireEvent.click(checkboxBForReportB)
        fireEvent.click(document.body.querySelector<HTMLButtonElement>('[data-attr="inbox-report-spaces-save"]')!)

        await waitFor(() => {
            expect(document.body.querySelector('[data-attr="inbox-report-spaces-dialog"]')).not.toBeInTheDocument()
        })
        expect(postedReportIds).toEqual([REPORT_ID, REPORT_B_ID])

        // Once report A's first save settles, its row controls re-enable.
        resolveFirstPost!([200, makeSpace(SPACE_B, 'Billing')])
        await waitFor(() => {
            expect(rowAddBtn).not.toHaveAttribute('aria-disabled', 'true')
            expect(rowRemoveBtn).not.toHaveAttribute('aria-disabled', 'true')
        })
    })

    it('constrains the checkbox label and text wrapper in ReportSpacesDialog so a 100-character unbroken name truncates', async () => {
        const unbrokenName = 'a'.repeat(100)
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [makeSpace(SPACE_A, unbrokenName)] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        render(
            <TooltipProvider>
                <ReportSpacesDialog surface="inbox_row" />
            </TooltipProvider>
        )

        openReportSpacesDialog(makeReport([SPACE_A]), 'inbox_row')

        const option = await waitFor(() => {
            const el = document.body.querySelector<HTMLElement>(
                `[data-attr="inbox-report-spaces-option"][data-space-id="${SPACE_A}"]`
            )
            if (!el) {
                throw new Error('Space option not rendered yet')
            }
            return el
        })

        expect(option).toHaveClass(
            'min-w-0',
            'max-w-full',
            'overflow-hidden',
            '[&_[data-slot=control-label]]:w-full',
            '[&_[data-slot=control-label]]:max-w-full',
            '[&_[data-slot=control-label]]:min-w-0',
            '[&_[data-slot=control-label-text]]:min-w-0',
            '[&_[data-slot=control-label-text]]:flex-1',
            '[&_[data-slot=control-label-text]]:overflow-hidden'
        )
        const label = option.querySelector('[data-slot="control-label"]')
        const labelText = option.querySelector('[data-slot="control-label-text"]')
        expect(label).toBeInTheDocument()
        expect(labelText).toBeInTheDocument()
        expect(labelText?.querySelector('.truncate')).toHaveTextContent(unbrokenName)
    })

    it('refreshes space and spaces-list counts when a report is dismissed or restored on SpaceReportsTab', async () => {
        let openReportsCount = 2
        let spaceFetchCalls = 0
        let spacesListCalls = 0
        const readyReport = makeReport([SPACE_A])
        const dismissedReport = { ...makeReport([SPACE_A]), status: SignalReportStatus.SUPPRESSED } as SignalReport
        let currentReport = readyReport

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [currentReport] },
                ],
                '/api/projects/:team_id/signals/spaces/': () => {
                    spacesListCalls += 1
                    return [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: [
                                {
                                    ...makeSpace(SPACE_A, 'Checkout'),
                                    counts: { open_reports: openReportsCount, scouts: 1, open_specs: 0 },
                                },
                            ],
                        },
                    ]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceFetchCalls += 1
                    return [
                        200,
                        {
                            ...makeSpace(SPACE_A, 'Checkout'),
                            counts: { open_reports: openReportsCount, scouts: 1, open_specs: 0 },
                        },
                    ]
                },
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [
                    200,
                    { count: openReportsCount, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
                '/api/projects/:team_id/signals/reports/:id/state/': async ({ request }) => {
                    const body = (await request.json()) as { state: string }
                    if (body.state === 'suppressed') {
                        openReportsCount = 1
                        currentReport = dismissedReport
                    } else {
                        openReportsCount = 2
                        currentReport = readyReport
                    }
                    return [200, currentReport]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const bulkLogic = inboxBulkActionsLogic()
        bulkLogic.mount()
        const listLogic = spacesListLogic()
        listLogic.mount()
        const mountedSpaceLogic = spaceLogic({ spaceId: SPACE_A })
        mountedSpaceLogic.mount()
        const overviewLogic = spaceOverviewLogic({ spaceId: SPACE_A })
        overviewLogic.mount()
        const spaceReportsLogic = reportListLogic(spaceReportsListLogicProps(SPACE_A))
        spaceReportsLogic.mount()
        try {
            await expectLogic(listLogic).toFinishAllListeners()
            await expectLogic(mountedSpaceLogic).toFinishAllListeners()
            await expectLogic(overviewLogic).toFinishAllListeners()
            await expectLogic(spaceReportsLogic, () => spaceReportsLogic.actions.ensureLoaded()).toFinishAllListeners()

            const spaceFetchesBeforeDismiss = spaceFetchCalls
            const listCallsBeforeDismiss = spacesListCalls
            spaceReportsLogic.actions.dismissReport(REPORT_ID, {
                reason: 'wontfix_irrelevant',
                note: '',
                correctedRepository: null,
            })
            await expectLogic(spaceReportsLogic).toFinishAllListeners()
            await expectLogic(mountedSpaceLogic).toFinishAllListeners()
            await expectLogic(listLogic).toFinishAllListeners()

            expect(spaceFetchCalls).toBeGreaterThan(spaceFetchesBeforeDismiss)
            expect(spacesListCalls).toBeGreaterThan(listCallsBeforeDismiss)
            expect(mountedSpaceLogic.values.space?.counts.open_reports).toBe(1)
            expect(listLogic.values.spaces[0]?.counts.open_reports).toBe(1)

            const spaceFetchesBeforeRestore = spaceFetchCalls
            const listCallsBeforeRestore = spacesListCalls
            spaceReportsLogic.actions.restoreReport(REPORT_ID, 'list_row')
            await expectLogic(spaceReportsLogic).toFinishAllListeners()
            await expectLogic(mountedSpaceLogic).toFinishAllListeners()
            await expectLogic(listLogic).toFinishAllListeners()

            expect(spaceFetchCalls).toBeGreaterThan(spaceFetchesBeforeRestore)
            expect(spacesListCalls).toBeGreaterThan(listCallsBeforeRestore)
            expect(mountedSpaceLogic.values.space?.counts.open_reports).toBe(2)
            expect(listLogic.values.spaces[0]?.counts.open_reports).toBe(2)
        } finally {
            spaceReportsLogic.unmount()
            overviewLogic.unmount()
            mountedSpaceLogic.unmount()
            listLogic.unmount()
            bulkLogic.unmount()
        }
    })

    it('shows an inline refresh error with retry in ReportSpacesDialog and SpaceFilterSubMenu when a reload fails while cached spaces remain', async () => {
        let shouldFail = false
        let listCalls = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/source_configs': { results: [] },
                '/api/projects/:team_id/signals/scout/configs': [],
                '/api/projects/:team_id/signals/spaces/': () => {
                    listCalls += 1
                    if (shouldFail) {
                        return [500, { detail: 'Spaces reload failed' }]
                    }
                    return [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: [makeSpace(SPACE_A, 'Checkout')],
                        },
                    ]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const listLogic = spacesListLogic()
        listLogic.mount()
        try {
            await expectLogic(listLogic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

            // Trigger a failed reload while Checkout stays cached.
            shouldFail = true
            listLogic.actions.loadSpaces()
            await expectLogic(listLogic).toDispatchActions(['loadSpacesFailure']).toFinishAllListeners()

            // 1. ReportSpacesDialog shows cached spaces plus the inline refresh error and retry.
            const dialogRender = render(
                <TooltipProvider>
                    <ReportSpacesDialog surface="inbox_row" />
                </TooltipProvider>
            )
            openReportSpacesDialog(makeReport([SPACE_A]), 'inbox_row')

            await waitFor(() => {
                expect(document.body.querySelector('[data-attr="inbox-report-spaces-option"]')).toBeInTheDocument()
                expect(
                    document.body.querySelector('[data-attr="inbox-report-spaces-refresh-error"]')
                ).toBeInTheDocument()
            })

            shouldFail = false
            const callsBeforeDialogRetry = listCalls
            fireEvent.click(
                document.body.querySelector<HTMLButtonElement>('[data-attr="inbox-report-spaces-refresh-retry"]')!
            )
            await waitFor(() => {
                expect(listCalls).toBeGreaterThan(callsBeforeDialogRetry)
                expect(
                    document.body.querySelector('[data-attr="inbox-report-spaces-refresh-error"]')
                ).not.toBeInTheDocument()
            })
            reportSpacesDialogLogic.findMounted()?.actions.closeDialog()
            dialogRender.unmount()

            // 2. SpaceFilterSubMenu also shows cached spaces plus the inline refresh error and retry.
            shouldFail = true
            listLogic.actions.loadSpaces()
            await expectLogic(listLogic).toDispatchActions(['loadSpacesFailure']).toFinishAllListeners()

            const menuRender = render(
                <TooltipProvider>
                    <QuillInboxFilterMenu />
                </TooltipProvider>
            )
            fireEvent.click(menuRender.container.querySelector<HTMLButtonElement>('[data-attr="inbox-filter-menu"]')!)
            const spaceTrigger = await waitFor(() => {
                const el = document.body.querySelector<HTMLButtonElement>('[data-attr="inbox-space-filter"]')
                if (!el) {
                    throw new Error('Space filter submenu trigger not rendered yet')
                }
                return el
            })
            fireEvent.click(spaceTrigger)

            await waitFor(() => {
                expect(document.body.querySelector('[data-attr="inbox-space-filter-option"]')).toBeInTheDocument()
                expect(
                    document.body.querySelector('[data-attr="inbox-space-filter-refresh-error"]')
                ).toBeInTheDocument()
            })

            shouldFail = false
            const callsBeforeMenuRetry = listCalls
            fireEvent.click(document.body.querySelector<HTMLButtonElement>('[data-attr="inbox-space-filter-retry"]')!)
            await waitFor(() => {
                expect(listCalls).toBeGreaterThan(callsBeforeMenuRetry)
                expect(
                    document.body.querySelector('[data-attr="inbox-space-filter-refresh-error"]')
                ).not.toBeInTheDocument()
            })
            menuRender.unmount()
        } finally {
            listLogic.unmount()
        }
    })
})
