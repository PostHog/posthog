import { MOCK_USER_UUID } from 'lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import api from 'lib/api'
import { ApiError, NetworkError, ResponseBodyReadError } from 'lib/api-error'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { myClaim } from '../__mocks__/inboxMocks'
import {
    INBOX_SCOPE_CLAIMED_BY_YOU,
    INBOX_SCOPE_NEEDS_YOU,
    INBOX_SCOPE_ENTIRE_PROJECT,
    INBOX_SCOPE_FOR_YOU,
    InboxReportSectionKey,
    InboxScope,
    SignalReport,
    SignalReportStatus,
} from '../types'
import { inboxBulkActionsLogic } from './inboxBulkActionsLogic'
import { inboxFiltersLogic } from './inboxFiltersLogic'
import {
    INBOX_REPORT_SECTION_LIST_PARAMS,
    reportListLogic,
    sectionListLogicProps,
    shouldDefaultToEntireProject,
} from './reportListLogic'

const REPORTS_URL = '/api/projects/:team_id/signals/reports/'
const REFRESH_METRICS_URL = '/api/projects/:team_id/signals/reports/refresh_metrics/'

it('uses the needs-decision view without an actionability filter that hides failed reports', () => {
    expect(INBOX_REPORT_SECTION_LIST_PARAMS['needs-decision']).toEqual({ view: 'needs_decision' })
})

function makeReport(id: string): SignalReport {
    return {
        id,
        title: `Report ${id}`,
        summary: 'summary',
        status: SignalReportStatus.READY,
        total_weight: 0,
        signal_count: 1,
        artefact_count: 0,
        is_suggested_reviewer: false,
        priority: 'P2',
        source_products: ['error_tracking'],
        created_at: '2026-06-11T10:00:00Z',
        updated_at: '2026-06-11T10:00:00Z',
    } satisfies SignalReport
}

describe('reportListLogic', () => {
    test.each([
        {
            name: 'two dropped connections',
            failures: [new NetworkError('network'), new NetworkError('network')],
            attempts: 3,
            recovered: { retry_count: 2, error_type: 'NetworkError', status: null },
        },
        {
            name: 'a truncated body',
            failures: [new ResponseBodyReadError('body stream failed')],
            attempts: 2,
            recovered: { retry_count: 1, error_type: 'ResponseBodyReadError', status: null },
        },
        {
            name: 'a malformed 200 body',
            failures: [new ApiError('Malformed JSON response')],
            attempts: 2,
            recovered: { retry_count: 1, status: null },
        },
        {
            name: 'a 503',
            failures: [new ApiError('unavailable', 503)],
            attempts: 2,
            recovered: { retry_count: 1, status: 503 },
        },
        {
            name: 'a 504',
            failures: [new ApiError('gateway timeout', 504)],
            attempts: 1,
            recovered: null,
        },
        {
            name: 'a drop that outlasts both retries',
            failures: [new NetworkError('network'), new NetworkError('network'), new NetworkError('network')],
            attempts: 3,
            recovered: null,
        },
    ])('first page after $name', async ({ failures, attempts, recovered }) => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                [REPORTS_URL]: { count: 1, next: null, previous: null, results: [makeReport('recovered')] },
            },
        })
        initKeaTests()
        const pending = [...failures]
        let pageAttempts = 0
        const realList = api.signalReports.list.bind(api.signalReports)
        const listSpy = jest.spyOn(api.signalReports, 'list').mockImplementation((params) => {
            if (params?.limit === 1) {
                return realList(params)
            }
            pageAttempts++
            const failure = pending.shift()
            return failure ? Promise.reject(failure) : realList(params)
        })
        const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined as any)
        jest.useFakeTimers()
        const logic = reportListLogic(sectionListLogicProps('needs-decision'))
        logic.mount()
        try {
            logic.actions.ensureLoaded()
            await jest.advanceTimersByTimeAsync(10_000)
            await expectLogic(logic).toFinishAllListeners()

            expect(pageAttempts).toBe(attempts)
            expect(logic.values.reportsLoadFailed).toBe(recovered === null)
            expect(logic.values.reports).toEqual(recovered === null ? [] : [makeReport('recovered')])
            const recoveries = captureSpy.mock.calls.filter(([event]) => event === 'Inbox report list retry recovered')
            expect(recoveries.map(([, properties]) => properties)).toEqual(
                recovered === null ? [] : [expect.objectContaining({ section_key: 'needs-decision', ...recovered })]
            )
        } finally {
            logic.unmount()
            jest.useRealTimers()
            listSpy.mockRestore()
            captureSpy.mockRestore()
        }
    })

    it('loads monitoring from the server without a browser rollout flag', async () => {
        const requests: string[] = []
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                [REPORTS_URL]: ({ request }) => {
                    requests.push(request.url)
                    return [200, { count: 1, next: null, previous: null, results: [makeReport('monitored')] }]
                },
            },
        })
        initKeaTests()
        const logic = reportListLogic({
            sectionKey: 'outcome-monitoring',
            listParams: INBOX_REPORT_SECTION_LIST_PARAMS['outcome-monitoring'],
        })
        logic.mount()
        try {
            await expectLogic(logic, () => logic.actions.ensureLoaded()).toFinishAllListeners()
            expect(requests.length).toBeGreaterThan(0)
            expect(requests.every((url) => new URL(url).searchParams.get('status') === 'monitoring')).toBe(true)
            expect(logic.values).toMatchObject({ count: 1, reports: [makeReport('monitored')] })
        } finally {
            logic.unmount()
        }
    })

    describe('shouldDefaultToEntireProject', () => {
        const base = {
            sectionKey: 'needs-decision' as InboxReportSectionKey,
            scope: INBOX_SCOPE_FOR_YOU as InboxScope,
            hasUserChosenScope: false,
            hasResolvedUser: true,
            count: 0 as number | null,
        }

        it('switches to Entire project when a fresh user has zero assigned reports', () => {
            expect(shouldDefaultToEntireProject(base)).toBe(true)
        })

        it.each<[string, Partial<typeof base>]>([
            // The user has reports assigned – keep them on For you.
            ['user has assigned reports', { count: 3 }],
            // The user deliberately picked a scope – never override it, even with zero reports.
            ['user chose their scope', { hasUserChosenScope: true }],
            // Only the primary section (Needs decision) drives the default.
            ['not the primary section', { sectionKey: 'monitoring' as InboxReportSectionKey }],
            // Already off For you – nothing to default.
            ['already entire project', { scope: INBOX_SCOPE_ENTIRE_PROJECT as InboxScope }],
            // Count for For-you scope is only meaningful once the user's uuid has resolved.
            ['user not resolved yet', { hasResolvedUser: false }],
            // Count request in flight / failed (null) is not treated as "zero".
            ['count not loaded', { count: null }],
        ])('stays put when %s', (_label, override) => {
            expect(shouldDefaultToEntireProject({ ...base, ...override })).toBe(false)
        })
    })

    // The flat list pages every state through `loadMore`, so it must append from the loaded offset
    // and stay quiet once the server says there is nothing further.
    describe('list paging', () => {
        const FIRST_PAGE = Array.from({ length: 10 }, (_, i) => makeReport(`page-1-${i}`))
        const SECOND_PAGE = [makeReport('page-2-0')]
        let requestedOffsets: (string | null)[]
        let requestedRankingIds: (string | null)[]
        let logic: ReturnType<typeof reportListLogic.build>

        beforeEach(async () => {
            requestedOffsets = []
            requestedRankingIds = []
            useMocks({
                get: {
                    // Reviewer scope loads alongside the list; an empty map keeps it out of the way.
                    '/api/projects/:team_id/signals/reports/available_reviewers': {},
                    [REPORTS_URL]: ({ request }) => {
                        const { searchParams } = new URL(request.url)
                        const offset = searchParams.get('offset')
                        // The header count fires a separate count-only request; not a page.
                        if (searchParams.get('limit') !== '1') {
                            requestedOffsets.push(offset)
                            requestedRankingIds.push(searchParams.get('ranking_id'))
                        }
                        const firstPage = offset === '0' || offset === null
                        return [
                            200,
                            {
                                count: FIRST_PAGE.length + SECOND_PAGE.length,
                                // A non-null `next` is what tells the section there are more pages.
                                next: firstPage ? 'http://localhost/api/projects/997/signals/reports/?offset=50' : null,
                                previous: null,
                                results: firstPage ? FIRST_PAGE : SECOND_PAGE,
                                ranker: 'personal',
                                ranking_id: 'personal-ranking-1',
                            },
                        ]
                    },
                },
            })
            initKeaTests()
            logic = reportListLogic({
                sectionKey: 'needs-decision',
                listParams: INBOX_REPORT_SECTION_LIST_PARAMS['needs-decision'],
            })
            logic.mount()
            logic.actions.ensureLoaded()
            await expectLogic(logic).toFinishAllListeners()
        })

        afterEach(() => logic.unmount())

        // A bulk claim returns no rows, so the lists show its claims only after they reload. A failed request
        // can still have saved some claims on the server.
        it.each(['bulkClaimSuccess', 'bulkClaimFailure'] as const)('reloads the first page after %s', async (end) => {
            const bulkLogic = inboxBulkActionsLogic()
            bulkLogic.mount()
            requestedOffsets = []

            bulkLogic.actions[end]()
            await expectLogic(logic).toFinishAllListeners()

            expect(requestedOffsets).toEqual(['0'])
            bulkLogic.unmount()
        })

        it('appends the next server page from the loaded offset, then stops', async () => {
            logic.actions.loadMore()
            await expectLogic(logic).toFinishAllListeners()

            expect(requestedOffsets).toEqual(['0', String(FIRST_PAGE.length)])
            // A personal ranking rebuilt between pages must not reorder the rows already on screen.
            expect(requestedRankingIds).toEqual([null, 'personal-ranking-1'])
            expect(logic.values.reports).toHaveLength(FIRST_PAGE.length + SECOND_PAGE.length)

            // The second page came back with `next: null`, so a further loadMore fires no request.
            logic.actions.loadMore()
            await expectLogic(logic).toFinishAllListeners()
            expect(requestedOffsets).toEqual(['0', String(FIRST_PAGE.length)])
        })

        // The flat list merges the states by merge key, so a state loaded after a rebuild must use the
        // ranking of the states already on screen. Recommended gets a personal ranking in one flag arm.
        it('loads a later state from the personal ranking the loaded states use', async () => {
            expect(logic.values.loadedPersonalOrder).toBe(true)
            const laterLogic = reportListLogic(sectionListLogicProps('monitoring'))
            laterLogic.mount()
            requestedRankingIds = []

            laterLogic.actions.ensureLoaded()
            await expectLogic(laterLogic).toFinishAllListeners()

            expect(requestedRankingIds).toEqual(['personal-ranking-1'])
            laterLogic.unmount()
        })

        // A Needs you scope stored while its flag is off falls back to For you.
        it.each([
            { scope: INBOX_SCOPE_FOR_YOU, sent: { suggested_reviewers: MOCK_USER_UUID } },
            { scope: INBOX_SCOPE_CLAIMED_BY_YOU, sent: { assignee: 'mine' } },
            { scope: INBOX_SCOPE_NEEDS_YOU, needsYouFlag: true, sent: { needs_you: 'true' } },
            { scope: INBOX_SCOPE_NEEDS_YOU, needsYouFlag: false, sent: { suggested_reviewers: MOCK_USER_UUID } },
            {
                scope: 'teammate:t-1',
                sent: { suggested_reviewers: 't-1', scope: 'teammate', teammate_uuid: 't-1' },
            },
            { scope: INBOX_SCOPE_ENTIRE_PROJECT, sent: {} },
            // The Quill list leads with a For you group here, so the server pages that group first.
            { scope: INBOX_SCOPE_ENTIRE_PROJECT, quillUi: true, sent: { for_you_first: 'true' } },
            { scope: INBOX_SCOPE_FOR_YOU, quillUi: true, sent: { suggested_reviewers: MOCK_USER_UUID } },
        ] as { scope: InboxScope; needsYouFlag?: boolean; quillUi?: boolean; sent: Record<string, string> }[])(
            'narrows the $scope request to $sent with the Needs you flag $needsYouFlag and Quill $quillUi',
            ({ scope, needsYouFlag, quillUi, sent }) => {
                featureFlagLogic.actions.setFeatureFlags(
                    [FEATURE_FLAGS.INBOX_NEEDS_YOU_SCOPE, FEATURE_FLAGS.TODAY_RAIL_NAV],
                    {
                        [FEATURE_FLAGS.INBOX_NEEDS_YOU_SCOPE]: !!needsYouFlag,
                        [FEATURE_FLAGS.TODAY_RAIL_NAV]: !!quillUi,
                        [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: quillUi ? 'test' : 'control',
                    }
                )
                logic.actions.setScope(scope)
                const {
                    suggested_reviewers,
                    assignee,
                    needs_you,
                    scope: sentScope,
                    teammate_uuid,
                    for_you_first,
                } = logic.values.listApiParams
                expect({
                    suggested_reviewers,
                    assignee,
                    needs_you,
                    scope: sentScope,
                    teammate_uuid,
                    for_you_first,
                }).toEqual({
                    suggested_reviewers: undefined,
                    assignee: undefined,
                    needs_you: undefined,
                    scope: undefined,
                    teammate_uuid: undefined,
                    for_you_first: undefined,
                    ...sent,
                })
            }
        )

        it.each([
            { name: 'tags the row with a new claim', scope: INBOX_SCOPE_ENTIRE_PROJECT, assignee: myClaim },
            { name: 'drops a released row from Claimed by you', scope: INBOX_SCOPE_CLAIMED_BY_YOU, assignee: null },
        ] as { name: string; scope: InboxScope; assignee: SignalReport['assignee'] }[])(
            'a claim change in the detail pane $name',
            async ({ scope, assignee }) => {
                const bulkLogic = inboxBulkActionsLogic()
                bulkLogic.mount()
                logic.actions.setScope(scope)
                await expectLogic(logic).toFinishAllListeners()
                const countBefore = logic.values.totalCount ?? 0

                bulkLogic.actions.reportClaimChanged(FIRST_PAGE[0].id, assignee)
                await expectLogic(logic).toFinishAllListeners()

                const row = logic.values.reports.find((r) => r.id === FIRST_PAGE[0].id)
                if (assignee) {
                    expect(row?.assignee).toEqual(assignee)
                } else {
                    expect(row).toBeUndefined()
                    expect(logic.values.totalCount).toBe(countBefore - 1)
                }
                bulkLogic.unmount()
            }
        )

        // A failed next page keeps the loaded rows and `hasMore`, and the scroll sentinel may sit
        // inside the viewport without re-firing. The flag is what surfaces the retry control, and a
        // plain `loadMore` must be able to fetch the page again.
        it('flags a failed next page and clears the flag on a successful retry', async () => {
            let failNextPage = true
            useMocks({
                get: {
                    [REPORTS_URL]: ({ request }) => {
                        const offset = new URL(request.url).searchParams.get('offset')
                        if (offset && offset !== '0') {
                            if (failNextPage) {
                                failNextPage = false
                                return [500, {}]
                            }
                            return [
                                200,
                                {
                                    count: FIRST_PAGE.length + SECOND_PAGE.length,
                                    next: null,
                                    previous: null,
                                    results: SECOND_PAGE,
                                },
                            ]
                        }
                        return [
                            200,
                            {
                                count: FIRST_PAGE.length + SECOND_PAGE.length,
                                next: 'http://localhost/api/projects/997/signals/reports/?offset=50',
                                previous: null,
                                results: FIRST_PAGE,
                            },
                        ]
                    },
                },
            })

            logic.actions.loadMore()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.pageLoadFailed).toBe(true)
            expect(logic.values.reports).toHaveLength(FIRST_PAGE.length)

            logic.actions.loadMore()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.pageLoadFailed).toBe(false)
            expect(logic.values.reports).toHaveLength(FIRST_PAGE.length + SECOND_PAGE.length)
        })

        it('takes the count of a loaded section from its reloaded page, not from a late count of the old query', async () => {
            logic.actions.setScope(INBOX_SCOPE_ENTIRE_PROJECT)
            await expectLogic(logic).toFinishAllListeners()
            const MINE = FIRST_PAGE.slice(0, 3)
            const requests: string[] = []
            let releaseOldCount: () => void = () => {}
            const heldOldCount = new Promise<void>((resolve) => {
                releaseOldCount = resolve
            })
            useMocks({
                get: {
                    [REPORTS_URL]: async ({ request }) => {
                        const params = new URL(request.url).searchParams
                        if (params.get('count_only') === 'true') {
                            requests.push(`count:${params.get('assignee') ?? 'all'}`)
                            await heldOldCount
                            return [200, { count: 99, next: null, previous: null, results: [] }]
                        }
                        requests.push(`page:${params.get('assignee') ?? 'all'}`)
                        return [200, { count: MINE.length, next: null, previous: null, results: MINE }]
                    },
                },
            })

            logic.actions.loadCount()
            logic.actions.setScope(INBOX_SCOPE_CLAIMED_BY_YOU)
            await expectLogic(logic).toDispatchActions(['loadReportsSuccess'])
            releaseOldCount()
            await expectLogic(logic).toFinishAllListeners()

            expect(requests).toEqual(['count:all', 'page:mine'])
            expect(logic.values.count).toBe(MINE.length)
        })

        it('takes the count of a loaded section from its reloaded page, not from a count the bulk action outran', async () => {
            const REMAINING = FIRST_PAGE.slice(0, 4)
            let releaseOldCount: () => void = () => {}
            const heldOldCount = new Promise<void>((resolve) => {
                releaseOldCount = resolve
            })
            useMocks({
                get: {
                    [REPORTS_URL]: async ({ request }) => {
                        if (new URL(request.url).searchParams.get('count_only') === 'true') {
                            await heldOldCount
                            return [200, { count: FIRST_PAGE.length, next: null, previous: null, results: [] }]
                        }
                        return [200, { count: REMAINING.length, next: null, previous: null, results: REMAINING }]
                    },
                },
            })
            const bulkLogic = inboxBulkActionsLogic()
            bulkLogic.mount()

            logic.actions.loadCount()
            bulkLogic.actions.bulkDismissSuccess()
            await expectLogic(logic).toDispatchActions(['loadReportsSuccess'])
            releaseOldCount()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.count).toBe(REMAINING.length)
            bulkLogic.unmount()
        })

        it.each(
            [
                { name: 'claim', scope: INBOX_SCOPE_ENTIRE_PROJECT, before: null, after: myClaim },
                { name: 'release', scope: INBOX_SCOPE_ENTIRE_PROJECT, before: myClaim, after: null },
                {
                    name: 'release from Claimed by you',
                    scope: INBOX_SCOPE_CLAIMED_BY_YOU,
                    before: myClaim,
                    after: null,
                },
            ].flatMap((testCase) => ['first', 'next'].map((page) => ({ ...testCase, page })))
        )('keeps a $name while the $page page loads', async ({ scope, before, after, page }) => {
            const bulkLogic = inboxBulkActionsLogic()
            bulkLogic.mount()
            try {
                logic.actions.setScope(scope)
                await expectLogic(logic).toFinishAllListeners()
                logic.actions.setReportAssignee(FIRST_PAGE[0].id, before)
                const staleRows = page === 'first' ? logic.values.reportsResponse!.results : SECOND_PAGE
                let releasePage: () => void = () => {}
                const heldPage = new Promise<void>((resolve) => {
                    releasePage = resolve
                })
                useMocks({
                    get: {
                        [REPORTS_URL]: async () => {
                            await heldPage
                            return [
                                200,
                                {
                                    count: FIRST_PAGE.length + SECOND_PAGE.length,
                                    next: null,
                                    previous: null,
                                    results: staleRows,
                                },
                            ]
                        },
                    },
                })

                if (page === 'first') {
                    logic.actions.loadReports()
                } else {
                    logic.actions.loadMore()
                }
                bulkLogic.actions.reportClaimChanged(FIRST_PAGE[0].id, after)
                const expectedRow = scope === INBOX_SCOPE_CLAIMED_BY_YOU ? undefined : { assignee: after }
                if (expectedRow) {
                    expect(logic.values.reports.find((r) => r.id === FIRST_PAGE[0].id)).toMatchObject(expectedRow)
                } else {
                    expect(logic.values.reports.find((r) => r.id === FIRST_PAGE[0].id)).toBeUndefined()
                }
                const rowsAfterWrite = logic.values.reports
                releasePage()
                await expectLogic(logic).toFinishAllListeners()

                expect(logic.values.reports).toEqual([...rowsAfterWrite, ...(page === 'next' ? SECOND_PAGE : [])])
            } finally {
                bulkLogic.unmount()
            }
        })

        it('keeps a row removed while the next page is in flight out of the appended list', async () => {
            let releasePage: () => void = () => {}
            const heldPage = new Promise<void>((resolve) => {
                releasePage = resolve
            })
            useMocks({
                get: {
                    [REPORTS_URL]: async () => {
                        await heldPage
                        return [
                            200,
                            {
                                count: FIRST_PAGE.length + SECOND_PAGE.length,
                                next: null,
                                previous: null,
                                results: [FIRST_PAGE[3], ...SECOND_PAGE],
                            },
                        ]
                    },
                },
            })

            logic.actions.loadMore()
            logic.actions.removeReport(FIRST_PAGE[3].id)
            releasePage()
            await expectLogic(logic).toDispatchActions(['loadMoreReportsSuccess'])

            expect(logic.values.reports.map((r) => r.id)).toEqual([
                ...FIRST_PAGE.filter((r) => r.id !== FIRST_PAGE[3].id).map((r) => r.id),
                ...SECOND_PAGE.map((r) => r.id),
            ])
        })

        // A refetch reloads only the first page, so a reviewer edit must drop the row in place or the
        // reader loses their scroll position in a long list.
        it.each([
            {
                name: 'drops the row once the scoped reviewer is removed',
                scope: 'teammate:t-1',
                after: [],
                dropped: true,
            },
            {
                name: 'keeps the row while the scoped reviewer stays',
                scope: 'teammate:t-1',
                after: ['t-1'],
                dropped: false,
            },
            {
                name: 'keeps the row when no reviewer scope applies',
                scope: INBOX_SCOPE_ENTIRE_PROJECT,
                after: [],
                dropped: false,
            },
            {
                name: 'marks the row as yours once you are added',
                scope: INBOX_SCOPE_ENTIRE_PROJECT,
                after: [MOCK_USER_UUID],
                dropped: false,
                suggestedToMe: true,
            },
        ] as { name: string; scope: InboxScope; after: string[]; dropped: boolean; suggestedToMe?: boolean }[])(
            '$name',
            async ({ scope, after, dropped, suggestedToMe = false }) => {
                const bulkLogic = inboxBulkActionsLogic()
                bulkLogic.mount()
                logic.actions.setScope(scope)
                await expectLogic(logic).toFinishAllListeners()
                logic.actions.loadMore()
                await expectLogic(logic).toFinishAllListeners()
                requestedOffsets = []

                // One more reviewer than `after` names, as a reviewer known only by a GitHub login carries no uuid.
                bulkLogic.actions.reportReviewersChanged(FIRST_PAGE[3].id, after, after.length + 1)
                await expectLogic(logic).toFinishAllListeners()

                const loadedCount = FIRST_PAGE.length + SECOND_PAGE.length
                expect(logic.values.reports.map((r) => r.id).includes(FIRST_PAGE[3].id)).toBe(!dropped)
                expect(logic.values.reports).toHaveLength(dropped ? loadedCount - 1 : loadedCount)
                const row = logic.values.reports.find((r) => r.id === FIRST_PAGE[3].id)
                expect(row ? [row.is_suggested_reviewer, row.suggested_reviewer_count] : 'dropped').toEqual(
                    dropped ? 'dropped' : [suggestedToMe, after.length + 1]
                )
                expect(requestedOffsets).toEqual([])
                bulkLogic.unmount()
            }
        )

        it.each([
            { scope: INBOX_SCOPE_FOR_YOU, dropped: true },
            { scope: `teammate:${MOCK_USER_UUID}`, dropped: true },
            { scope: 'teammate:t-1', dropped: false },
            { scope: INBOX_SCOPE_ENTIRE_PROJECT, dropped: false },
        ] as { scope: InboxScope; dropped: boolean }[])(
            'unassigning me under $scope drops the row: $dropped',
            async ({ scope, dropped }) => {
                const mine = FIRST_PAGE.map((r, i) =>
                    i === 3 ? { ...r, is_suggested_reviewer: true, suggested_reviewer_count: 1 } : r
                )
                useMocks({
                    get: { [REPORTS_URL]: { count: mine.length, next: null, previous: null, results: mine } },
                })
                const bulkLogic = inboxBulkActionsLogic()
                bulkLogic.mount()
                logic.actions.setScope(scope)
                await expectLogic(logic).toFinishAllListeners()

                bulkLogic.actions.unassignedMe([mine[3].id])
                await expectLogic(logic).toFinishAllListeners()

                const row = logic.values.reports.find((r) => r.id === mine[3].id)
                expect(row ? [row.is_suggested_reviewer, row.suggested_reviewer_count] : 'dropped').toEqual(
                    dropped ? 'dropped' : [false, 0]
                )
                bulkLogic.unmount()
            }
        )
    })

    describe.each(['closed', 'outcome-monitoring'] as const)('%s state availability', (sectionKey) => {
        let projectReports: number
        let logic: ReturnType<typeof reportListLogic.build>

        beforeEach(async () => {
            projectReports = 0
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/available_reviewers': {},
                    [REPORTS_URL]: ({ request }) => {
                        const params = new URL(request.url).searchParams
                        if (
                            params.get('count_only') === 'true' &&
                            !params.has('priority') &&
                            !params.has('suggested_reviewers')
                        ) {
                            return [200, { count: projectReports, next: null, previous: null, results: [] }]
                        }
                        return [200, { count: 0, next: null, previous: null, results: [] }]
                    },
                },
            })
            initKeaTests()
            logic = reportListLogic(sectionListLogicProps(sectionKey))
            logic.mount()
            inboxFiltersLogic.actions.setPriorityFilter(['P0'])
            logic.actions.ensureLoaded()
            await expectLogic(logic).toFinishAllListeners()
        })

        afterEach(() => logic.unmount())

        it('rechecks the project independently of scoped rows when the loaded section refreshes', async () => {
            expect(logic.values.hasProjectReports).toBe(false)

            projectReports = 1
            logic.actions.refresh()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.hasProjectReports).toBe(true)
            expect(logic.values.reports).toEqual([])

            projectReports = 0
            await expectLogic(logic, () => logic.actions.refresh()).toFinishAllListeners()
            expect(logic.values.hasProjectReports).toBe(false)
        })
    })

    // A scope change while a request for the old query is in flight. The old response lands last,
    // and the list must still show only the new query's rows.
    describe('query change while a request is in flight', () => {
        const ALL = Array.from({ length: 10 }, (_, i) => makeReport(`all-${i}`))
        const MINE = [makeReport('mine-0')]
        let heldOffset: string
        let releaseOldQuery: () => void
        let logic: ReturnType<typeof reportListLogic.build>

        beforeEach(() => {
            const oldQueryHeld = new Promise<void>((resolve) => {
                releaseOldQuery = resolve
            })
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/available_reviewers': {},
                    [REPORTS_URL]: async ({ request }) => {
                        const params = new URL(request.url).searchParams
                        if (params.get('assignee') === 'mine' || params.get('scout') === 'my-custom-scout') {
                            return [200, { count: MINE.length, next: null, previous: null, results: MINE }]
                        }
                        if (params.get('offset') === heldOffset) {
                            await oldQueryHeld
                        }
                        const firstPage = params.get('offset') === '0'
                        return [
                            200,
                            {
                                count: ALL.length + 1,
                                next: firstPage ? 'http://localhost/api/projects/997/signals/reports/?offset=50' : null,
                                previous: null,
                                results: firstPage ? ALL : [makeReport('all-page-2')],
                            },
                        ]
                    },
                },
            })
            initKeaTests()
            logic = reportListLogic({
                sectionKey: 'needs-decision',
                listParams: INBOX_REPORT_SECTION_LIST_PARAMS['needs-decision'],
            })
            logic.mount()
        })

        afterEach(() => logic.unmount())

        it.each([
            { request: 'first page', offset: '0', change: 'scope' },
            { request: 'next page', offset: String(ALL.length), change: 'scope' },
            { request: 'first page', offset: '0', change: 'source' },
            { request: 'next page', offset: String(ALL.length), change: 'source' },
        ])('drops the late $request of the old query after a $change change', async ({ offset, change }) => {
            heldOffset = offset
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.INBOX_SOURCE_FILTER], {
                [FEATURE_FLAGS.INBOX_SOURCE_FILTER]: true,
            })
            logic.actions.ensureLoaded()
            if (offset !== '0') {
                await expectLogic(logic).toDispatchActions(['loadReportsSuccess'])
                logic.actions.loadMore()
            }

            if (change === 'scope') {
                logic.actions.setScope(INBOX_SCOPE_CLAIMED_BY_YOU)
            } else {
                inboxFiltersLogic.actions.setSourceFilter({ kind: 'scout', value: 'my-custom-scout' })
            }
            await expectLogic(logic).toDispatchActions(['loadReportsSuccess'])
            releaseOldQuery()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.reports.map((r) => r.id)).toEqual(['mine-0'])
            expect(logic.values.totalCount).toBe(MINE.length)
        })
    })

    // The list skips the ClickHouse source lookup so it renders from Postgres alone. The source line
    // must then fill in from one follow-up request, and a refresh must ask again so new sources show.
    describe('lazy source line', () => {
        let logic: ReturnType<typeof reportListLogic.build>
        let includeSourceMetadata: (string | null)[]
        let queriedReportIds: string[][]
        let scoutName: string

        beforeEach(async () => {
            includeSourceMetadata = []
            queriedReportIds = []
            scoutName = 'signals-scout-support'
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/available_reviewers': {},
                    [REPORTS_URL]: ({ request }) => {
                        const { searchParams } = new URL(request.url)
                        if (searchParams.get('count_only') !== 'true') {
                            includeSourceMetadata.push(searchParams.get('include_source_metadata'))
                        }
                        return [
                            200,
                            {
                                count: 2,
                                next: null,
                                previous: null,
                                results: ['scouted', 'no-signals'].map((id) => ({
                                    ...makeReport(id),
                                    source_products: [],
                                    scout_name: null,
                                })),
                            },
                        ]
                    },
                },
                post: {
                    '/api/projects/:team_id/signals/reports/source_metadata/': async ({ request }) => {
                        const { report_ids } = (await request.json()) as { report_ids: string[] }
                        queriedReportIds.push(report_ids)
                        return [
                            200,
                            {
                                reports: report_ids.map((id) =>
                                    id === 'scouted'
                                        ? { id, source_products: ['signals_scout'], scout_name: scoutName }
                                        : { id, source_products: [], scout_name: null }
                                ),
                            },
                        ]
                    },
                },
            })
            initKeaTests()
            logic = reportListLogic({
                sectionKey: 'needs-decision',
                listParams: INBOX_REPORT_SECTION_LIST_PARAMS['needs-decision'],
            })
            logic.mount()
            logic.actions.ensureLoaded()
            await expectLogic(logic).toFinishAllListeners()
        })

        afterEach(() => logic.unmount())

        it('fills the source line after the rows load and refreshes it with the rows', async () => {
            expect(includeSourceMetadata).toEqual(['false'])
            expect(queriedReportIds).toEqual([['scouted', 'no-signals']])
            expect(
                logic.values.reports.map(({ id, source_products, scout_name }) => ({ id, source_products, scout_name }))
            ).toEqual([
                { id: 'scouted', source_products: ['signals_scout'], scout_name: 'signals-scout-support' },
                { id: 'no-signals', source_products: [], scout_name: null },
            ])

            scoutName = 'signals-scout-billing'
            logic.actions.refresh()
            await expectLogic(logic).toFinishAllListeners()
            expect(queriedReportIds).toEqual([
                ['scouted', 'no-signals'],
                ['scouted', 'no-signals'],
            ])
            expect(logic.values.reports[0].scout_name).toEqual('signals-scout-billing')
        })

        test.each([
            { status: 500, reported: true },
            { status: 504, reported: false },
        ])('files a $status from the source line as an exception: $reported', async ({ status, reported }) => {
            useMocks({ post: { '/api/projects/:team_id/signals/reports/source_metadata/': () => [status, {}] } })
            const captureExceptionSpy = jest
                .spyOn(posthog, 'captureException')
                .mockImplementation(() => undefined as any)
            try {
                logic.actions.loadReportSourceMeta(['scouted'])
                await expectLogic(logic).toFinishAllListeners()
                expect(captureExceptionSpy).toHaveBeenCalledTimes(reported ? 1 : 0)
            } finally {
                captureExceptionSpy.mockRestore()
            }
        })
    })

    // Which rows get a CI glyph, and which pull requests the batch endpoint is asked about. A landed
    // or dropped pull request has no CI worth reading, and asking about it spends a GitHub call.
    describe('pull requests still in flight on the page', () => {
        let logic: ReturnType<typeof reportListLogic.build>

        const withPr = (id: string, overrides: Partial<SignalReport>): SignalReport => ({
            ...makeReport(id),
            implementation_pr_url: `https://github.com/PostHog/posthog/pull/${id}`,
            ...overrides,
        })

        beforeEach(async () => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/available_reviewers': {},
                    '/api/projects/:team_id/signals/reports/pr_ci_statuses/': { statuses: [] },
                    [REPORTS_URL]: () => [
                        200,
                        {
                            count: 6,
                            next: null,
                            previous: null,
                            results: [
                                withPr('1', {}),
                                withPr('2', { implementation_pr_merged: true }),
                                withPr('3', { status: SignalReportStatus.SUPPRESSED }),
                                withPr('5', { implementation_pr_state: 'draft' }),
                                withPr('6', { implementation_pr_state: 'closed' }),
                                makeReport('4'),
                            ],
                        },
                    ],
                },
            })
            initKeaTests()
            logic = reportListLogic({
                sectionKey: 'monitoring',
                listParams: INBOX_REPORT_SECTION_LIST_PARAMS['monitoring'],
            })
            logic.mount()
            logic.actions.ensureLoaded()
            await expectLogic(logic).toFinishAllListeners()
        })

        afterEach(() => logic.unmount())

        it('counts the rows whose pull request is still in flight, drafts included', () => {
            expect(logic.values.livePrReportIds).toEqual(['1', '5'])
        })
    })
    // Snapshots refresh on read, like error tracking counts: a loaded page sends the ids whose saved
    // number is missing or old, and the reply's numbers land on the rows without touching the prose.
    describe('metric snapshots', () => {
        const staleMetric = {
            metric_id: 'affected-users',
            title: 'Affected users',
            kind: 'affected_users' as const,
            role: 'primary' as const,
            value: 17,
            value_at: '2026-06-11T10:00:00Z',
            series: [3, 5, 9],
            value_format: 'count' as const,
            unit: 'users',
        }
        let requestedIds: string[][]
        let logic: ReturnType<typeof reportListLogic.build>

        beforeEach(async () => {
            requestedIds = []
            const stale = { ...makeReport('stale'), metrics: [staleMetric] }
            const fresh = {
                ...makeReport('fresh'),
                metrics: [{ ...staleMetric, value_at: new Date(Date.now() - 60_000).toISOString() }],
            }
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/available_reviewers': {},
                    [REPORTS_URL]: [
                        200,
                        { count: 3, next: null, previous: null, results: [stale, fresh, makeReport('bare')] },
                    ],
                },
                post: {
                    [REFRESH_METRICS_URL]: async ({ request }) => {
                        const body = (await request.json()) as { report_ids: string[] }
                        requestedIds.push(body.report_ids)
                        return [
                            200,
                            {
                                reports: [
                                    {
                                        id: 'stale',
                                        metrics: [
                                            {
                                                ...staleMetric,
                                                value: 21,
                                                value_at: '2026-06-12T10:00:00Z',
                                                series: [5, 9, 21],
                                            },
                                        ],
                                    },
                                ],
                            },
                        ]
                    },
                },
            })
            initKeaTests()
            featureFlagLogic.mount()
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.SIGNALS_REPORT_METRICS], {
                [FEATURE_FLAGS.SIGNALS_REPORT_METRICS]: true,
            })
            logic = reportListLogic({
                sectionKey: 'needs-decision',
                listParams: INBOX_REPORT_SECTION_LIST_PARAMS['needs-decision'],
            })
            logic.mount()
            logic.actions.ensureLoaded()
            await expectLogic(logic).toFinishAllListeners()
        })

        afterEach(() => logic.unmount())

        it('sends only the stale rows and merges the refreshed numbers onto them', () => {
            expect(requestedIds).toEqual([['stale']])
            const byId = Object.fromEntries(logic.values.reports.map((report) => [report.id, report]))
            expect(byId.stale.metrics?.[0]).toMatchObject({ value: 21, series: [5, 9, 21] })
            expect(byId.stale.title).toBe('Report stale')
            expect(byId.fresh.metrics?.[0].value).toBe(17)
        })

        it('sends nothing while the metrics flag is off', async () => {
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.SIGNALS_REPORT_METRICS], {
                [FEATURE_FLAGS.SIGNALS_REPORT_METRICS]: false,
            })
            logic.actions.refreshReportMetrics(['stale'])
            await expectLogic(logic).toFinishAllListeners()

            expect(requestedIds).toEqual([['stale']])
        })
    })
    describe('unassignMe', () => {
        let requests: { method: string; body: unknown }[]
        let logic: ReturnType<typeof reportListLogic.build>

        beforeEach(async () => {
            requests = []
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/available_reviewers': {},
                    [REPORTS_URL]: { count: 1, next: null, previous: null, results: [makeReport('r1')] },
                },
                post: {
                    '/api/projects/:team_id/signals/reports/:id/reviewers/me/': async ({ request }) => {
                        requests.push({ method: 'POST', body: await request.json() })
                        return [204, null]
                    },
                },
                delete: {
                    '/api/projects/:team_id/signals/reports/:id/reviewers/me/': () => {
                        requests.push({ method: 'DELETE', body: null })
                        return [204, null]
                    },
                },
            })
            initKeaTests()
            logic = reportListLogic({
                sectionKey: 'needs-decision',
                listParams: INBOX_REPORT_SECTION_LIST_PARAMS['needs-decision'],
            })
            logic.mount()
            logic.actions.ensureLoaded()
            await expectLogic(logic).toFinishAllListeners()
        })

        afterEach(() => logic.unmount())

        // A dropped reason would remove you silently, so research would never learn why.
        test.each([
            ['with a reason', 'wrong_area' as const, 'POST'],
            ['without a reason', undefined, 'DELETE'],
        ])('%s', async (_case, reason, method) => {
            logic.actions.unassignMe('r1', 'context_menu', reason)
            await expectLogic(logic).toFinishAllListeners()

            expect(requests).toHaveLength(1)
            expect(requests[0].method).toEqual(method)
            if (reason) {
                expect(requests[0].body).toEqual({ removal_reason: reason })
            }
        })
    })
})
