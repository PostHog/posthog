import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { kea, listeners } from 'kea'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { toast } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { type SpaceApi, SpaceSetupStatusEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { inboxSceneLogic } from '../../inbox/inboxSceneLogic'
import { inboxReportDetailLogic } from '../../inbox/logics/inboxReportDetailLogic'
import { reportListLogic, sectionListLogicProps } from '../../inbox/logics/reportListLogic'
import { type SignalReport, SignalReportStatus } from '../../inbox/types'
import { keepFieldsWrittenDuringFetch } from '../../inbox/utils/reportFreshness'
import { spaceOverviewLogic } from '../overview/spaceOverviewLogic'
import { spaceLogic } from '../spaceLogic'
import { spacesListLogic } from '../spacesListLogic'
import { diffReportSpaces, reportSpaceIds, spaceReportsListLogicProps } from './reportSpaceIds'
import { openReportSpacesDialog, reportSpacesDialogLogic } from './reportSpacesDialogLogic'
import { SPACE_REPORTS_EVENTS } from './spaceReportsAnalytics'

const SPACE_A = '11111111-1111-4111-8111-111111111111'
const SPACE_B = '22222222-2222-4222-8222-222222222222'
const SPACE_C = '33333333-3333-4333-8333-333333333333'
const REPORT_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
const REPORT_B_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'

const FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

function makeSpace(id: string, name: string, openReports: number = 1): SpaceApi {
    return {
        id,
        name,
        description: `${name} product area`,
        collection_id: `col-${id}`,
        collection_path: name,
        context_notebook_short_id: `nb-${id}`,
        goals: [],
        counts: { open_reports: openReports, scouts: 1, open_specs: 0 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
    }
}

function makeReport(spaceIds: string[] = [], id: string = REPORT_ID): SignalReport {
    return {
        id,
        title: 'Checkout confirmation fails on retry',
        summary: 'Users see a spinner after retrying payment.',
        status: SignalReportStatus.READY,
        total_weight: 10,
        signal_count: 3,
        artefact_count: 1,
        is_suggested_reviewer: false,
        priority: 'P1',
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T12:00:00Z',
        space_ids: spaceIds,
    } as SignalReport
}

describe('reportSpacesDialogLogic', () => {
    let logic: ReturnType<typeof reportSpacesDialogLogic.build> | null = null

    const cleanupFns: Array<() => void> = []

    beforeEach(() => {
        initKeaTests()
        featureFlagLogic.mount()
    })

    afterEach(() => {
        while (cleanupFns.length > 0) {
            cleanupFns.pop()?.()
        }
        logic?.unmount()
        logic = null
    })

    const mountSyncedLogics = async (): Promise<{
        listLogic: ReturnType<typeof spacesListLogic.build>
        spaceALogic: ReturnType<typeof spaceLogic.build>
        spaceAReportsLogic: ReturnType<typeof reportListLogic.build>
        inboxListLogic: ReturnType<typeof reportListLogic.build>
        detailLogic: ReturnType<typeof inboxReportDetailLogic.build>
        dialogLogic: ReturnType<typeof reportSpacesDialogLogic.build>
        unmountAll: () => void
    }> => {
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)
        const listLogic = spacesListLogic()
        listLogic.mount()
        const spaceALogic = spaceLogic({ spaceId: SPACE_A })
        spaceALogic.mount()
        const spaceAReportsLogic = reportListLogic(spaceReportsListLogicProps(SPACE_A))
        spaceAReportsLogic.mount()
        const inboxListLogic = reportListLogic(sectionListLogicProps('needs-decision'))
        inboxListLogic.mount()
        const detailLogic = inboxReportDetailLogic({ reportId: REPORT_ID, report: makeReport([SPACE_A]) })
        detailLogic.mount()
        const dialogLogic = reportSpacesDialogLogic()
        dialogLogic.mount()
        logic = dialogLogic

        let unmounted = false
        const unmountAll = (): void => {
            if (unmounted) {
                return
            }
            unmounted = true
            listLogic.unmount()
            spaceALogic.unmount()
            spaceAReportsLogic.unmount()
            inboxListLogic.unmount()
            detailLogic.unmount()
        }
        cleanupFns.push(unmountAll)

        try {
            await expectLogic(spaceAReportsLogic, () =>
                spaceAReportsLogic.actions.ensureLoaded()
            ).toFinishAllListeners()
            await expectLogic(inboxListLogic, () => inboxListLogic.actions.ensureLoaded()).toFinishAllListeners()
            await expectLogic(spaceALogic).toFinishAllListeners()
            await expectLogic(listLogic).toFinishAllListeners()
        } catch (error) {
            unmountAll()
            throw error
        }

        return {
            listLogic,
            spaceALogic,
            spaceAReportsLogic,
            inboxListLogic,
            detailLogic,
            dialogLogic,
            unmountAll,
        }
    }

    const setupDeferredPostReportTest = (): {
        postAStarted: Promise<void>
        getResolvePostA: () => ((value: [number, any]) => void) | null
        inboxListLogic: ReturnType<typeof reportListLogic.build>
    } => {
        let resolvePostA: ((value: [number, any]) => void) | null = null
        let notifyPostAStarted: (() => void) | null = null
        const postAStarted = new Promise<void>((resolve) => {
            notifyPostAStarted = resolve
        })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': () => [
                    200,
                    {
                        count: 2,
                        next: null,
                        previous: null,
                        results: [makeReport([SPACE_A], REPORT_ID), makeReport([SPACE_C], REPORT_B_ID)],
                    },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () =>
                    new Promise((resolve) => {
                        resolvePostA = resolve
                        notifyPostAStarted?.()
                    }),
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => [204, null],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const inboxListLogic = reportListLogic(sectionListLogicProps('needs-decision'))
        inboxListLogic.mount()
        return { postAStarted, getResolvePostA: () => resolvePostA, inboxListLogic }
    }

    it('computes added and removed spaces accurately', () => {
        expect(diffReportSpaces([SPACE_A, SPACE_B], [SPACE_B, SPACE_C])).toEqual({
            toAdd: [SPACE_C],
            toRemove: [SPACE_A],
        })
        expect(diffReportSpaces([SPACE_A], [SPACE_A])).toEqual({ toAdd: [], toRemove: [] })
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
    ])('does not open and sends no spaces requests when %s', async (_label, flags) => {
        let requests = 0
        useMocks({
            post: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => {
                    requests += 1
                    return [200, makeSpace(SPACE_A, 'Checkout')]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => {
                    requests += 1
                    return [204, null]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], flags)

        logic = reportSpacesDialogLogic()
        logic.mount()
        const report = makeReport([SPACE_A])

        await expectLogic(logic, () => {
            logic!.actions.openDialog(report, 'inbox_row')
        }).toFinishAllListeners()
        expect(logic.values.isOpen).toBe(false)

        await expectLogic(logic, () => {
            logic!.actions.removeReportFromSpace(SPACE_A, report)
        }).toFinishAllListeners()

        expect(requests).toBe(0)
    })

    it('sends POST for newly checked spaces, DELETE for unchecked spaces, and syncs lists, detail, and counts', async () => {
        const addedCalls: Array<{ spaceId: string; reportIds: string[] }> = []
        const removedCalls: Array<{ spaceId: string; reportId: string }> = []
        let spaceAReloads = 0
        let spacesListReloads = 0
        const serverSpaces = new Set<string>([SPACE_A])

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': ({ request }) => {
                    const spaceId = new URL(request.url).searchParams.get('space_id')
                    const report = makeReport([...serverSpaces])
                    const results = !spaceId || serverSpaces.has(spaceId) ? [report] : []
                    return [200, { count: results.length, next: null, previous: null, results }]
                },
                '/api/projects/:team_id/signals/reports/:report_id/artefacts': () => [200, { count: 0, results: [] }],
                '/api/projects/:team_id/signals/reports/:report_id/signals': () => [200, { report: null, signals: [] }],
                '/api/projects/:team_id/signals/reports/:report_id/checks/': () => [200, { checks: [] }],
                '/api/projects/:team_id/signals/spaces/': () => {
                    spacesListReloads += 1
                    return [
                        200,
                        {
                            count: 2,
                            next: null,
                            previous: null,
                            results: [makeSpace(SPACE_A, 'Checkout'), makeSpace(SPACE_B, 'Billing')],
                        },
                    ]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': ({ params }) => {
                    if (params.id === SPACE_A) {
                        spaceAReloads += 1
                    }
                    return [200, makeSpace(String(params.id), params.id === SPACE_A ? 'Checkout' : 'Billing')]
                },
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
                '/api/projects/:team_id/signals/spaces/:id/reports/': async ({ request, params }) => {
                    const body = (await request.json()) as { report_ids: string[] }
                    addedCalls.push({ spaceId: String(params.id), reportIds: body.report_ids })
                    serverSpaces.add(String(params.id))
                    return [200, makeSpace(String(params.id), 'Billing', 2)]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': ({ params }) => {
                    removedCalls.push({ spaceId: String(params.id), reportId: String(params.report_id) })
                    serverSpaces.delete(String(params.id))
                    return [204, null]
                },
            },
        })
        const { listLogic, spaceALogic, spaceAReportsLogic, inboxListLogic, detailLogic, dialogLogic, unmountAll } =
            await mountSyncedLogics()

        try {
            const reloadsBefore = spaceAReloads
            const listReloadsBefore = spacesListReloads

            dialogLogic.actions.openDialog(makeReport([SPACE_A]), 'report_page')
            expect(dialogLogic.values.isOpen).toBe(true)
            expect(dialogLogic.values.selectedSpaceIds).toEqual([SPACE_A])
            expect(dialogLogic.values.hasChanges).toBe(false)

            // Uncheck SPACE_A and check SPACE_B.
            dialogLogic.actions.toggleSpace(SPACE_A)
            dialogLogic.actions.toggleSpace(SPACE_B)
            expect(dialogLogic.values.hasChanges).toBe(true)

            await expectLogic(dialogLogic, () => dialogLogic.actions.saveReportSpaces())
                .toDispatchActions(['saveReportSpacesSucceeded'])
                .toFinishAllListeners()
            await expectLogic(spaceAReportsLogic).toFinishAllListeners()
            await expectLogic(spaceALogic).toFinishAllListeners()
            await expectLogic(listLogic).toFinishAllListeners()

            expect(addedCalls).toEqual([{ spaceId: SPACE_B, reportIds: [REPORT_ID] }])
            expect(removedCalls).toEqual([{ spaceId: SPACE_A, reportId: REPORT_ID }])
            expect(dialogLogic.values.isOpen).toBe(false)
            expect(spaceAReportsLogic.values.reports).toEqual([])
            expect(reportSpaceIds(inboxListLogic.values.reports[0])).toEqual([SPACE_B])
            expect(reportSpaceIds(detailLogic.values.report)).toEqual([SPACE_B])
            expect(spaceAReloads).toBeGreaterThan(reloadsBefore)
            expect(spacesListReloads).toBeGreaterThan(listReloadsBefore)
        } finally {
            unmountAll()
        }
    })

    it('keeps dialog open on partial failure and updates initialSpaceIds with committed writes so retry sends only the failed change', async () => {
        let addAttempts = 0
        let removeAttempts = 0
        useMocks({
            post: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => {
                    addAttempts += 1
                    if (addAttempts === 1) {
                        return [500, { detail: 'Space write failed' }]
                    }
                    return [200, makeSpace(SPACE_B, 'Billing')]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => {
                    removeAttempts += 1
                    return [204, null]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        logic = reportSpacesDialogLogic()
        logic.mount()

        logic.actions.openDialog(makeReport([SPACE_A]), 'inbox_row')
        logic.actions.toggleSpace(SPACE_A)
        logic.actions.toggleSpace(SPACE_B)

        await expectLogic(logic, () => logic!.actions.saveReportSpaces())
            .toDispatchActions(['saveReportSpacesFailed'])
            .toFinishAllListeners()

        expect(logic.values.isOpen).toBe(true)
        expect(logic.values.saveError).toBe('Space write failed')
        // Removal of SPACE_A succeeded, so initialSpaceIds is now empty while selectedSpaceIds keeps SPACE_B.
        expect(logic.values.initialSpaceIds).toEqual([])
        expect(logic.values.selectedSpaceIds).toEqual([SPACE_B])
        expect(removeAttempts).toBe(1)
        expect(addAttempts).toBe(1)

        // Retrying only replays the failed POST for SPACE_B, never the already-committed DELETE for SPACE_A.
        await expectLogic(logic, () => logic!.actions.saveReportSpaces())
            .toDispatchActions(['saveReportSpacesSucceeded'])
            .toFinishAllListeners()

        expect(removeAttempts).toBe(1)
        expect(addAttempts).toBe(2)
        expect(logic.values.isOpen).toBe(false)
    })

    it('removes a report from the current space and refreshes the space count', async () => {
        const deleted: Array<{ spaceId: string; reportId: string }> = []
        let spaceReloads = 0
        const serverSpaces = new Set<string>([SPACE_A, SPACE_B])

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': ({ request }) => {
                    const spaceId = new URL(request.url).searchParams.get('space_id')
                    const results = !spaceId || serverSpaces.has(spaceId) ? [makeReport([...serverSpaces])] : []
                    return [200, { count: results.length, next: null, previous: null, results }]
                },
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceReloads += 1
                    return [200, makeSpace(SPACE_A, 'Checkout', 0)]
                },
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': ({ params }) => {
                    deleted.push({ spaceId: String(params.id), reportId: String(params.report_id) })
                    serverSpaces.delete(String(params.id))
                    return [204, null]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const spaceALogic = spaceLogic({ spaceId: SPACE_A })
        spaceALogic.mount()
        const spaceAReportsLogic = reportListLogic(spaceReportsListLogicProps(SPACE_A))
        spaceAReportsLogic.mount()
        logic = reportSpacesDialogLogic()
        logic.mount()

        try {
            await expectLogic(spaceAReportsLogic, () =>
                spaceAReportsLogic.actions.ensureLoaded()
            ).toFinishAllListeners()
            await expectLogic(spaceALogic).toFinishAllListeners()
            const reloadsBefore = spaceReloads

            await expectLogic(logic, () =>
                logic!.actions.removeReportFromSpace(SPACE_A, makeReport([SPACE_A, SPACE_B]))
            ).toFinishAllListeners()
            await expectLogic(spaceAReportsLogic).toFinishAllListeners()
            await expectLogic(spaceALogic).toFinishAllListeners()

            expect(deleted).toEqual([{ spaceId: SPACE_A, reportId: REPORT_ID }])
            expect(spaceAReportsLogic.values.reports).toEqual([])
            expect(spaceReloads).toBeGreaterThan(reloadsBefore)
        } finally {
            spaceALogic.unmount()
            spaceAReportsLogic.unmount()
        }
    })

    it('reconciles a 404 DELETE in the dialog using fresh server memberships as the retry baseline without losing concurrent additions', async () => {
        const deletedSpaceIds: string[] = []
        let postAttempts = 0
        let reportRefreshes = 0
        let spaceAReloads = 0
        let spacesListReloads = 0
        let serverSpaceIds: string[] = [SPACE_C]
        let listCallsForA = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': ({ request }) => {
                    const spaceId = new URL(request.url).searchParams.get('space_id')
                    if (spaceId === SPACE_A) {
                        listCallsForA += 1
                        // Initial load shows stale row before another user removed A and added C.
                        const results = listCallsForA === 1 ? [makeReport([SPACE_A])] : []
                        return [200, { count: results.length, next: null, previous: null, results }]
                    }
                    return [200, { count: 1, next: null, previous: null, results: [makeReport([SPACE_A])] }]
                },
                '/api/projects/:team_id/signals/reports/:report_id/': () => {
                    reportRefreshes += 1
                    return [200, makeReport([...serverSpaceIds])]
                },
                '/api/projects/:team_id/signals/reports/:report_id/artefacts': () => [200, { count: 0, results: [] }],
                '/api/projects/:team_id/signals/reports/:report_id/signals': () => [200, { report: null, signals: [] }],
                '/api/projects/:team_id/signals/reports/:report_id/checks/': () => [200, { checks: [] }],
                '/api/projects/:team_id/signals/spaces/': () => {
                    spacesListReloads += 1
                    return [
                        200,
                        {
                            count: 3,
                            next: null,
                            previous: null,
                            results: [
                                makeSpace(SPACE_A, 'Checkout', 0),
                                makeSpace(SPACE_B, 'Billing', 0),
                                makeSpace(SPACE_C, 'Mobile', 1),
                            ],
                        },
                    ]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': ({ params }) => {
                    if (params.id === SPACE_A) {
                        spaceAReloads += 1
                    }
                    return [200, makeSpace(String(params.id), 'Checkout', 0)]
                },
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
                '/api/projects/:team_id/signals/spaces/:id/reports/': ({ params }) => {
                    postAttempts += 1
                    if (postAttempts === 1) {
                        return [500, { detail: 'Could not add to Billing' }]
                    }
                    serverSpaceIds = [...new Set([...serverSpaceIds, String(params.id)])]
                    return [200, makeSpace(SPACE_B, 'Billing', 1)]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': ({ params }) => {
                    deletedSpaceIds.push(String(params.id))
                    return [404, { detail: 'Not found.' }]
                },
            },
        })
        const { listLogic, spaceALogic, spaceAReportsLogic, inboxListLogic, detailLogic, dialogLogic, unmountAll } =
            await mountSyncedLogics()

        try {
            const reloadsBefore = spaceAReloads
            const listReloadsBefore = spacesListReloads

            dialogLogic.actions.openDialog(makeReport([SPACE_A]), 'space_row')
            dialogLogic.actions.toggleSpace(SPACE_A)
            dialogLogic.actions.toggleSpace(SPACE_B)

            await expectLogic(dialogLogic, () => dialogLogic.actions.saveReportSpaces())
                .toDispatchActions(['saveReportSpacesFailed'])
                .toFinishAllListeners()
            await expectLogic(spaceAReportsLogic).toFinishAllListeners()
            await expectLogic(spaceALogic).toFinishAllListeners()
            await expectLogic(listLogic).toFinishAllListeners()

            // Fresh memberships [SPACE_C] become the new baseline, with only the failed add (SPACE_B) re-applied.
            expect(dialogLogic.values.initialSpaceIds).toEqual([SPACE_C])
            expect(dialogLogic.values.selectedSpaceIds).toEqual([SPACE_C, SPACE_B])
            expect(spaceAReportsLogic.values.reports).toEqual([])
            expect(reportSpaceIds(detailLogic.values.report)).toEqual([SPACE_C])
            expect(reportSpaceIds(inboxListLogic.values.reports[0])).toEqual([SPACE_C])
            expect(reportRefreshes).toBe(1)
            expect(spaceAReloads).toBeGreaterThan(reloadsBefore)
            expect(spacesListReloads).toBeGreaterThan(listReloadsBefore)
            expect(deletedSpaceIds).toEqual([SPACE_A])
            expect(postAttempts).toBe(1)

            // Retrying only replays POST for SPACE_B, never deletes SPACE_A or SPACE_C, and preserves SPACE_C locally.
            await expectLogic(dialogLogic, () => dialogLogic.actions.saveReportSpaces())
                .toDispatchActions(['saveReportSpacesSucceeded'])
                .toFinishAllListeners()

            expect(deletedSpaceIds).toEqual([SPACE_A])
            expect(postAttempts).toBe(2)
            expect(dialogLogic.values.isOpen).toBe(false)
            expect(reportSpaceIds(detailLogic.values.report)).toEqual([SPACE_C, SPACE_B])
            expect(reportSpaceIds(inboxListLogic.values.reports[0])).toEqual([SPACE_C, SPACE_B])
        } finally {
            unmountAll()
        }
    })

    it('reconciles a 404 DELETE on direct row removal by reloading the space list and refreshing report and space counts', async () => {
        let reportRefreshes = 0
        let spaceAReloads = 0
        let listCallsForA = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': () => {
                    listCallsForA += 1
                    const results = listCallsForA === 1 ? [makeReport([SPACE_A])] : []
                    return [200, { count: results.length, next: null, previous: null, results }]
                },
                '/api/projects/:team_id/signals/reports/:report_id/': () => {
                    reportRefreshes += 1
                    return [200, makeReport([SPACE_C])]
                },
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceAReloads += 1
                    return [200, makeSpace(SPACE_A, 'Checkout', 0)]
                },
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => [404, { detail: 'Not found.' }],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const spaceALogic = spaceLogic({ spaceId: SPACE_A })
        spaceALogic.mount()
        const spaceAReportsLogic = reportListLogic(spaceReportsListLogicProps(SPACE_A))
        spaceAReportsLogic.mount()
        logic = reportSpacesDialogLogic()
        logic.mount()

        try {
            await expectLogic(spaceAReportsLogic, () =>
                spaceAReportsLogic.actions.ensureLoaded()
            ).toFinishAllListeners()
            await expectLogic(spaceALogic).toFinishAllListeners()
            const reloadsBefore = spaceAReloads

            await expectLogic(logic, () =>
                logic!.actions.removeReportFromSpace(SPACE_A, makeReport([SPACE_A]))
            ).toFinishAllListeners()
            await expectLogic(spaceAReportsLogic).toFinishAllListeners()
            await expectLogic(spaceALogic).toFinishAllListeners()

            expect(spaceAReportsLogic.values.reports).toEqual([])
            expect(reportRefreshes).toBe(1)
            expect(spaceAReloads).toBeGreaterThan(reloadsBefore)
        } finally {
            spaceALogic.unmount()
            spaceAReportsLogic.unmount()
        }
    })

    it.each([
        ['fails', 500 as const],
        ['succeeds', 200 as const],
    ])(
        'ignores a stale save completion when an earlier dialog save %s after another report dialog opens, while reconciling committed writes',
        async (_label, postStatus) => {
            const { postAStarted, getResolvePostA, inboxListLogic } = setupDeferredPostReportTest()
            logic = reportSpacesDialogLogic()
            logic.mount()

            try {
                await expectLogic(inboxListLogic, () => inboxListLogic.actions.ensureLoaded()).toFinishAllListeners()

                // Start saving report A (remove SPACE_A, add SPACE_B) from detail page.
                logic.actions.openDialog(makeReport([SPACE_A], REPORT_ID), 'report_page')
                logic.actions.toggleSpace(SPACE_A)
                logic.actions.toggleSpace(SPACE_B)
                logic.actions.saveReportSpaces()
                await postAStarted
                const resolvePostA = getResolvePostA()
                expect(resolvePostA).not.toBeNull()

                // User navigates back and opens dialog for report B while report A's save is still pending.
                logic.actions.openDialog(makeReport([SPACE_C], REPORT_B_ID), 'inbox_row')
                logic.actions.toggleSpace(SPACE_A)
                expect(logic.values.isOpen).toBe(true)
                expect(logic.values.report?.id).toBe(REPORT_B_ID)
                expect(logic.values.initialSpaceIds).toEqual([SPACE_C])
                expect(logic.values.selectedSpaceIds).toEqual([SPACE_C, SPACE_A])

                // Report A's pending POST now settles.
                resolvePostA!(
                    postStatus === 500
                        ? [500, { detail: 'Report A write failed' }]
                        : [200, makeSpace(SPACE_B, 'Billing', 1)]
                )
                await expectLogic(logic).toFinishAllListeners()

                // Dialog for report B is completely untouched by report A's completion.
                expect(logic.values.isOpen).toBe(true)
                expect(logic.values.report?.id).toBe(REPORT_B_ID)
                expect(logic.values.initialSpaceIds).toEqual([SPACE_C])
                expect(logic.values.selectedSpaceIds).toEqual([SPACE_C, SPACE_A])
                expect(logic.values.saveError).toBeNull()
                expect(logic.values.saving).toBe(false)

                // Report A's committed writes still reconciled into mounted lists.
                const rowA = inboxListLogic.values.reports.find((r) => r.id === REPORT_ID)
                expect(reportSpaceIds(rowA)).toEqual(postStatus === 500 ? [] : [SPACE_B])
            } finally {
                inboxListLogic.unmount()
            }
        }
    )

    it('refuses a second membership write for the same report while a direct removal is pending and applies the removal as a delta', async () => {
        let resolveDeleteA: ((value: [number, any]) => void) | null = null
        let notifyDeleteAStarted: (() => void) | null = null
        const deleteAStarted = new Promise<void>((resolve) => {
            notifyDeleteAStarted = resolve
        })
        let postAttempts = 0
        let deleteAttempts = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [makeReport([SPACE_A, SPACE_B])] },
                ],
                '/api/projects/:team_id/signals/reports/:report_id/artefacts': () => [200, { count: 0, results: [] }],
                '/api/projects/:team_id/signals/reports/:report_id/signals': () => [200, { report: null, signals: [] }],
                '/api/projects/:team_id/signals/reports/:report_id/checks/': () => [200, { checks: [] }],
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => {
                    postAttempts += 1
                    return [200, makeSpace(SPACE_C, 'Mobile', 1)]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => {
                    deleteAttempts += 1
                    return new Promise((resolve) => {
                        resolveDeleteA = resolve
                        notifyDeleteAStarted?.()
                    })
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const inboxListLogic = reportListLogic(sectionListLogicProps('needs-decision'))
        inboxListLogic.mount()
        const detailLogic = inboxReportDetailLogic({ reportId: REPORT_ID, report: makeReport([SPACE_A, SPACE_B]) })
        detailLogic.mount()
        const sceneLogic = inboxSceneLogic()
        sceneLogic.mount()
        sceneLogic.actions.seedSelectedReport(makeReport([SPACE_A, SPACE_B]))
        logic = reportSpacesDialogLogic()
        logic.mount()

        try {
            await expectLogic(inboxListLogic, () => inboxListLogic.actions.ensureLoaded()).toFinishAllListeners()

            // Start direct removal from SPACE_A using a stale row object that only knows [SPACE_A].
            logic.actions.removeReportFromSpace(SPACE_A, makeReport([SPACE_A]))
            await deleteAStarted
            expect(resolveDeleteA).not.toBeNull()
            expect(logic.values.pendingReportIds).toEqual([REPORT_ID])

            // While DELETE A is pending, overlapping dialog open and second removal for the same report are refused.
            openReportSpacesDialog(makeReport([SPACE_A]), 'space_row')
            expect(logic.values.isOpen).toBe(false)
            logic.actions.openDialog(makeReport([SPACE_A]), 'space_row')
            expect(logic.values.isOpen).toBe(false)
            logic.actions.removeReportFromSpace(SPACE_B, makeReport([SPACE_A, SPACE_B]))
            expect(deleteAttempts).toBe(1)
            expect(postAttempts).toBe(0)

            // When DELETE A returns, only SPACE_A is removed as a delta, preserving SPACE_B everywhere.
            resolveDeleteA!([204, null])
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.pendingReportIds).toEqual([])
            expect(reportSpaceIds(inboxListLogic.values.reports[0])).toEqual([SPACE_B])
            expect(reportSpaceIds(detailLogic.values.report)).toEqual([SPACE_B])
            expect(reportSpaceIds(sceneLogic.values.selectedReport)).toEqual([SPACE_B])
        } finally {
            inboxListLogic.unmount()
            detailLogic.unmount()
            sceneLogic.unmount()
        }
    })

    it('refuses a second write for the same report while a 404 reconciliation GET is pending, while allowing another report to save', async () => {
        let resolveGet: ((value: [number, any]) => void) | null = null
        let notifyGetStarted: (() => void) | null = null
        const getStarted = new Promise<void>((resolve) => {
            notifyGetStarted = resolve
        })
        const postReportIds: string[] = []

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/:report_id/': () =>
                    new Promise((resolve) => {
                        resolveGet = resolve
                        notifyGetStarted?.()
                    }),
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': async ({ request }) => {
                    const body = (await request.json()) as { report_ids: string[] }
                    postReportIds.push(...body.report_ids)
                    return [200, makeSpace(SPACE_B, 'Billing', 1)]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => [404, { detail: 'Not found.' }],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        logic = reportSpacesDialogLogic()
        logic.mount()

        // Start a dialog save whose DELETE returns 404 and kicks off a pending reconciliation GET.
        logic.actions.openDialog(makeReport([SPACE_A], REPORT_ID), 'inbox_row')
        logic.actions.toggleSpace(SPACE_A)
        logic.actions.saveReportSpaces()
        await getStarted
        expect(resolveGet).not.toBeNull()
        expect(logic.values.pendingReportIds).toEqual([REPORT_ID])

        // Cancelling the dialog while the reconciliation GET is pending keeps REPORT_ID locked.
        logic.actions.closeDialog()
        expect(logic.values.isOpen).toBe(false)
        expect(logic.values.pendingReportIds).toEqual([REPORT_ID])

        // A second write to REPORT_ID (reopening or direct removal) is refused while the GET has not settled.
        openReportSpacesDialog(makeReport([SPACE_A], REPORT_ID), 'inbox_row')
        expect(logic.values.isOpen).toBe(false)
        logic.actions.removeReportFromSpace(SPACE_A, makeReport([SPACE_A], REPORT_ID))
        expect(postReportIds).toEqual([])

        // A different report can still open and save normally while REPORT_ID's GET is still pending.
        logic.actions.openDialog(makeReport([], REPORT_B_ID), 'inbox_row')
        expect(logic.values.isOpen).toBe(true)
        logic.actions.toggleSpace(SPACE_B)
        await expectLogic(logic, () => logic!.actions.saveReportSpaces()).toDispatchActions([
            'saveReportSpacesSucceeded',
        ])
        expect(postReportIds).toEqual([REPORT_B_ID])

        // Once the reconciliation GET settles, REPORT_ID unlocks and can be saved again.
        resolveGet!([200, makeReport([SPACE_C], REPORT_ID)])
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.pendingReportIds).toEqual([])

        logic.actions.openDialog(makeReport([SPACE_C], REPORT_ID), 'inbox_row')
        expect(logic.values.isOpen).toBe(true)
        logic.actions.toggleSpace(SPACE_B)
        await expectLogic(logic, () => logic!.actions.saveReportSpaces())
            .toDispatchActions(['saveReportSpacesSucceeded'])
            .toFinishAllListeners()
        expect(postReportIds).toEqual([REPORT_B_ID, REPORT_ID])
    })

    it('keeps a retry lock held when a save fails and a failure listener retries the same report', async () => {
        let postAttempts = 0
        let resolveRetryPost: ((value: [number, any]) => void) | null = null
        let notifyRetryPostStarted: (() => void) | null = null
        const retryPostStarted = new Promise<void>((resolve) => {
            notifyRetryPostStarted = resolve
        })

        useMocks({
            post: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => {
                    postAttempts += 1
                    if (postAttempts === 1) {
                        return [500, { detail: 'First save failed' }]
                    }
                    return new Promise((resolve) => {
                        resolveRetryPost = resolve
                        notifyRetryPostStarted?.()
                    })
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        logic = reportSpacesDialogLogic()
        logic.mount()

        let retried = false
        let writeFinishedCount = 0
        const retryObserverLogic = kea([
            listeners({
                [reportSpacesDialogLogic.actionTypes.reportMembershipWriteFinished]: ({
                    reportId,
                }: {
                    reportId: string
                }) => {
                    if (reportId === REPORT_ID) {
                        writeFinishedCount += 1
                    }
                },
                [reportSpacesDialogLogic.actionTypes.saveReportSpacesFailed]: () => {
                    if (!retried) {
                        retried = true
                        logic!.actions.saveReportSpaces()
                    }
                },
            }),
        ])
        const observer = retryObserverLogic()
        observer.mount()

        try {
            logic.actions.openDialog(makeReport([], REPORT_ID), 'inbox_row')
            logic.actions.toggleSpace(SPACE_B)
            logic.actions.saveReportSpaces()

            await retryPostStarted
            await Promise.resolve()
            await Promise.resolve()

            expect(resolveRetryPost).not.toBeNull()
            expect(postAttempts).toBe(2)
            expect(writeFinishedCount).toBe(1)
            expect(logic.values.pendingReportIds).toEqual([REPORT_ID])
            expect(logic.values.saving).toBe(true)

            logic.actions.saveReportSpaces()
            expect(postAttempts).toBe(2)

            resolveRetryPost!([200, makeSpace(SPACE_B, 'Billing', 1)])
            await expectLogic(logic).toDispatchActions(['saveReportSpacesSucceeded']).toFinishAllListeners()

            expect(writeFinishedCount).toBe(2)
            expect(logic.values.pendingReportIds).toEqual([])
            expect(logic.values.isOpen).toBe(false)
        } finally {
            observer.unmount()
        }
    })

    it('applies failed save results as a delta to the current dialog baseline instead of restoring the pre-request snapshot', async () => {
        let resolvePost: ((value: [number, any]) => void) | null = null
        let notifyPostStarted: (() => void) | null = null
        const postStarted = new Promise<void>((resolve) => {
            notifyPostStarted = resolve
        })

        useMocks({
            post: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': () =>
                    new Promise((resolve) => {
                        resolvePost = resolve
                        notifyPostStarted?.()
                    }),
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        logic = reportSpacesDialogLogic()
        logic.mount()

        // Dialog starts with [SPACE_A], user checks SPACE_B and saves.
        logic.actions.openDialog(makeReport([SPACE_A], REPORT_ID), 'inbox_row')
        logic.actions.toggleSpace(SPACE_B)
        logic.actions.saveReportSpaces()
        await postStarted
        expect(resolvePost).not.toBeNull()

        // SPACE_A is dropped from the dialog baseline while POST SPACE_B is in flight.
        logic.actions.dropSpaceFromDialog(REPORT_ID, SPACE_A)
        expect(logic.values.initialSpaceIds).toEqual([])

        // POST SPACE_B fails with no reconciliation GET: baseline stays [] (does not restore [SPACE_A]).
        resolvePost!([500, { detail: 'Billing failed' }])
        await expectLogic(logic).toDispatchActions(['saveReportSpacesFailed']).toFinishAllListeners()

        expect(logic.values.initialSpaceIds).toEqual([])
        expect(logic.values.selectedSpaceIds).toEqual([SPACE_B])
        expect(logic.values.saveError).toBe('Billing failed')
    })

    it('closes as saved when a 404 reconciliation GET confirms every edit even though POST response was lost', async () => {
        let spaceBReloads = 0
        const toastSuccessSpy = jest.spyOn(toast, 'success').mockImplementation(() => '')

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/:report_id/': () => [200, makeReport([SPACE_B], REPORT_ID)],
                '/api/projects/:team_id/signals/spaces/:id/': ({ params }) => {
                    if (params.id === SPACE_B) {
                        spaceBReloads += 1
                    }
                    return [200, makeSpace(String(params.id), 'Billing', 1)]
                },
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [500, { detail: 'Response lost' }],
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => [404, { detail: 'Not found.' }],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const spaceBLogic = spaceLogic({ spaceId: SPACE_B })
        spaceBLogic.mount()
        logic = reportSpacesDialogLogic()
        logic.mount()

        try {
            await expectLogic(spaceBLogic).toFinishAllListeners()
            const reloadsBefore = spaceBReloads

            logic.actions.openDialog(makeReport([SPACE_A], REPORT_ID), 'inbox_row')
            logic.actions.toggleSpace(SPACE_A)
            logic.actions.toggleSpace(SPACE_B)

            await expectLogic(logic, () => logic!.actions.saveReportSpaces())
                .toDispatchActions(['saveReportSpacesSucceeded'])
                .toNotHaveDispatchedActions(['saveReportSpacesFailed'])
                .toFinishAllListeners()

            expect(logic.values.isOpen).toBe(false)
            expect(logic.values.saveError).toBeNull()
            expect(toastSuccessSpy).toHaveBeenCalledWith({ title: 'Updated spaces for this report' })
            expect(spaceBReloads).toBeGreaterThan(reloadsBefore)
        } finally {
            toastSuccessSpy.mockRestore()
            spaceBLogic.unmount()
        }
    })

    it.each([
        ['fails', 500 as const],
        ['succeeds', 200 as const],
    ])(
        'keeps dialog generations unique across remounts when mount 1 save %s, without touching mount 2 or throwing while unmounted',
        async (_label, postStatus) => {
            const { postAStarted, getResolvePostA, inboxListLogic } = setupDeferredPostReportTest()
            let mount1: ReturnType<typeof reportSpacesDialogLogic.build> | null = reportSpacesDialogLogic()
            mount1.mount()

            try {
                await expectLogic(inboxListLogic, () => inboxListLogic.actions.ensureLoaded()).toFinishAllListeners()

                // First dialog on mount 1 starts saving report A (remove SPACE_A, add SPACE_B).
                mount1.actions.openDialog(makeReport([SPACE_A], REPORT_ID), 'report_page')
                const firstToken = mount1.values.dialogGeneration
                mount1.actions.toggleSpace(SPACE_A)
                mount1.actions.toggleSpace(SPACE_B)
                mount1.actions.saveReportSpaces()
                await postAStarted
                const resolvePostA = getResolvePostA()
                expect(resolvePostA).not.toBeNull()

                // Unmount mount 1 completely, then remount and open the first dialog on mount 2 for report B.
                mount1.unmount()
                mount1 = null

                logic = reportSpacesDialogLogic()
                logic.mount()
                expect(logic.values.pendingReportIds).toEqual([REPORT_ID])
                logic.actions.openDialog(makeReport([SPACE_C], REPORT_B_ID), 'inbox_row')
                expect(logic.values.dialogGeneration).not.toBe(firstToken)
                logic.actions.toggleSpace(SPACE_A)

                // Settle mount 1's save for report A: mount 2's dialog for report B is untouched, and report A reconciles.
                resolvePostA!(
                    postStatus === 500
                        ? [500, { detail: 'Report A write failed' }]
                        : [200, makeSpace(SPACE_B, 'Billing', 1)]
                )
                await expectLogic(logic).toFinishAllListeners()

                expect(logic.values.isOpen).toBe(true)
                expect(logic.values.report?.id).toBe(REPORT_B_ID)
                expect(logic.values.initialSpaceIds).toEqual([SPACE_C])
                expect(logic.values.selectedSpaceIds).toEqual([SPACE_C, SPACE_A])
                expect(logic.values.saveError).toBeNull()
                expect(logic.values.pendingReportIds).toEqual([])

                const rowA = inboxListLogic.values.reports.find((r) => r.id === REPORT_ID)
                expect(reportSpaceIds(rowA)).toEqual(postStatus === 500 ? [] : [SPACE_B])
            } finally {
                mount1?.unmount()
                inboxListLogic.unmount()
            }
        }
    )

    it('reconciles committed writes without throwing when the dialog logic unmounts before completion', async () => {
        let resolvePost: ((value: [number, any]) => void) | null = null
        let notifyPostStarted: (() => void) | null = null
        const postStarted = new Promise<void>((resolve) => {
            notifyPostStarted = resolve
        })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [makeReport([SPACE_A], REPORT_ID)] },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/reports/source_metadata/': () => [200, { reports: [] }],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () =>
                    new Promise((resolve) => {
                        resolvePost = resolve
                        notifyPostStarted?.()
                    }),
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const inboxListLogic = reportListLogic(sectionListLogicProps('needs-decision'))
        inboxListLogic.mount()
        let dialog: ReturnType<typeof reportSpacesDialogLogic.build> | null = reportSpacesDialogLogic()
        dialog.mount()

        try {
            await expectLogic(inboxListLogic, () => inboxListLogic.actions.ensureLoaded()).toFinishAllListeners()

            dialog.actions.openDialog(makeReport([SPACE_A], REPORT_ID), 'inbox_row')
            dialog.actions.toggleSpace(SPACE_B)
            dialog.actions.saveReportSpaces()
            await postStarted

            // Unmount with no replacement host mounted.
            dialog.unmount()
            dialog = null
            expect(reportSpacesDialogLogic.findMounted()).toBeNull()

            // Completing the save does not throw and still reconciles into mounted lists.
            resolvePost!([200, makeSpace(SPACE_B, 'Billing', 1)])
            await expectLogic(inboxListLogic).toDispatchActions(['setReportSpaceIds']).toFinishAllListeners()
            expect(reportSpaceIds(inboxListLogic.values.reports[0])).toEqual([SPACE_A, SPACE_B])
        } finally {
            dialog?.unmount()
            inboxListLogic.unmount()
        }
    })

    it.each([
        ['direct removal 204 after gate turns off', 'remove' as const, 204 as const, 'gate_off' as const],
        ['direct removal 404 after gate turns off', 'remove' as const, 404 as const, 'gate_off' as const],
        ['direct removal 500 after gate turns off', 'remove' as const, 500 as const, 'gate_off' as const],
        ['direct removal 500 after team changes', 'remove' as const, 500 as const, 'team_changed' as const],
        ['dialog save 200 after gate turns off', 'save' as const, 200 as const, 'gate_off' as const],
        ['dialog save 200 after team changes', 'save' as const, 200 as const, 'team_changed' as const],
    ])('suppresses completion toasts and telemetry on %s', async (_label, mode, status, contextChange) => {
        let resolveRequest: ((value: [number, any]) => void) | null = null
        let notifyStarted: (() => void) | null = null
        const started = new Promise<void>((resolve) => {
            notifyStarted = resolve
        })

        useMocks({
            post: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': () =>
                    new Promise((resolve) => {
                        resolveRequest = resolve
                        notifyStarted?.()
                    }),
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () =>
                    new Promise((resolve) => {
                        resolveRequest = resolve
                        notifyStarted?.()
                    }),
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const toastSuccessSpy = jest.spyOn(toast, 'success').mockImplementation(() => '')
        const toastInfoSpy = jest.spyOn(toast, 'info').mockImplementation(() => '')
        const toastErrorSpy = jest.spyOn(toast, 'error').mockImplementation(() => '')
        const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)

        logic = reportSpacesDialogLogic()
        logic.mount()

        try {
            if (mode === 'remove') {
                logic.actions.removeReportFromSpace(SPACE_A, makeReport([SPACE_A]))
            } else {
                logic.actions.openDialog(makeReport([], REPORT_ID), 'inbox_row')
                logic.actions.toggleSpace(SPACE_B)
                captureSpy.mockClear()
                logic.actions.saveReportSpaces()
            }
            await started
            expect(resolveRequest).not.toBeNull()

            if (contextChange === 'gate_off') {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                })
            } else {
                teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: 8888 })
            }

            resolveRequest!(
                status === 204
                    ? [204, null]
                    : status === 200
                      ? [200, makeSpace(SPACE_B, 'Billing', 1)]
                      : [status, { detail: 'Failed' }]
            )
            await expectLogic(logic).toFinishAllListeners()

            expect(toastSuccessSpy).not.toHaveBeenCalled()
            expect(toastInfoSpy).not.toHaveBeenCalled()
            expect(toastErrorSpy).not.toHaveBeenCalled()
            const spacesEvents = captureSpy.mock.calls.filter(([event]) =>
                (Object.values(SPACE_REPORTS_EVENTS) as string[]).includes(String(event))
            )
            expect(spacesEvents).toEqual([])
        } finally {
            toastSuccessSpy.mockRestore()
            toastInfoSpy.mockRestore()
            toastErrorSpy.mockRestore()
            captureSpy.mockRestore()
        }
    })

    it.each([
        [
            'the spaces gate turns off',
            () =>
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...FLAGS_ON,
                    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                }),
        ],
        [
            'the current team changes',
            () => teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: 8888 }),
        ],
        ['the current team becomes null', () => teamLogic.actions.loadCurrentTeamSuccess(null)],
    ])('skips the post-404 reconciliation GET when %s while DELETE is in flight', async (_label, mutateContext) => {
        let resolveDelete: ((value: [number, any]) => void) | null = null
        let notifyDeleteStarted: (() => void) | null = null
        const deleteStarted = new Promise<void>((resolve) => {
            notifyDeleteStarted = resolve
        })
        let reportGets = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/:report_id/': () => {
                    reportGets += 1
                    return [200, makeReport([SPACE_C])]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () =>
                    new Promise((resolve) => {
                        resolveDelete = resolve
                        notifyDeleteStarted?.()
                    }),
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        logic = reportSpacesDialogLogic()
        logic.mount()

        logic.actions.openDialog(makeReport([SPACE_A]), 'inbox_row')
        logic.actions.toggleSpace(SPACE_A)
        logic.actions.saveReportSpaces()
        await deleteStarted
        expect(resolveDelete).not.toBeNull()

        mutateContext()
        resolveDelete!([404, { detail: 'Not found.' }])
        await expectLogic(logic).toFinishAllListeners()

        expect(reportGets).toBe(0)
    })

    it('preserves saved space_ids across an in-flight detail refresh via reportFreshness and is a no-op when space_ids did not change', async () => {
        let resolveGet: ((value: [number, any]) => void) | null = null
        let notifyGetStarted: (() => void) | null = null
        const getStarted = new Promise<void>((resolve) => {
            notifyGetStarted = resolve
        })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/:report_id/': () =>
                    new Promise((resolve) => {
                        resolveGet = resolve
                        notifyGetStarted?.()
                    }),
            },
            post: {
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => [200, makeSpace(SPACE_B, 'Billing', 1)],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const sceneLogic = inboxSceneLogic()
        sceneLogic.mount()
        logic = reportSpacesDialogLogic()
        logic.mount()

        try {
            const initial = makeReport([SPACE_A])
            sceneLogic.actions.seedSelectedReport(initial)

            // Start detail refresh that will return stale memberships ([SPACE_A]).
            sceneLogic.actions.loadSelectedReport({ id: REPORT_ID })
            await getStarted
            expect(resolveGet).not.toBeNull()

            // Save SPACE_B while the detail refresh is still in flight.
            logic.actions.openDialog(initial, 'report_page')
            logic.actions.toggleSpace(SPACE_B)
            await expectLogic(logic, () => logic!.actions.saveReportSpaces()).toDispatchActions([
                'saveReportSpacesSucceeded',
            ])

            expect(reportSpaceIds(sceneLogic.values.selectedReport)).toEqual([SPACE_A, SPACE_B])

            // Older GET response lands: saved memberships survive the refresh.
            await expectLogic(sceneLogic, () => {
                resolveGet!([200, makeReport([SPACE_A])])
            }).toDispatchActions(['loadSelectedReportSuccess'])

            expect(reportSpaceIds(sceneLogic.values.selectedReport)).toEqual([SPACE_A, SPACE_B])

            // Reopening the dialog from the refreshed detail report keeps both spaces checked.
            logic.actions.openDialog(sceneLogic.values.selectedReport!, 'report_page')
            expect(logic.values.selectedSpaceIds).toEqual([SPACE_A, SPACE_B])

            // Membership-equality check (not identity shortcut): distinct before/current copies with equal space sets
            // leave the fetched server copy untouched even when fetched holds different memberships.
            const beforeDistinct = makeReport([SPACE_A, SPACE_B])
            const currentEqualSet = makeReport([SPACE_B, SPACE_A])
            const fetchedDifferent = makeReport([SPACE_C])
            expect(keepFieldsWrittenDuringFetch(fetchedDifferent, beforeDistinct, currentEqualSet)).toBe(
                fetchedDifferent
            )
            expect(
                reportSpaceIds(keepFieldsWrittenDuringFetch(fetchedDifferent, beforeDistinct, currentEqualSet))
            ).toEqual([SPACE_C])
        } finally {
            sceneLogic.unmount()
        }
    })

    it('reloads Recent reports and Needs you on a mounted Overview after membership changes', async () => {
        let reportInSpaceA = true
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/spaces/:id/': () => [
                    200,
                    makeSpace(SPACE_A, 'Checkout', reportInSpaceA ? 1 : 0),
                ],
                '/api/projects/:team_id/signals/spaces/:id/reports/': () => {
                    const results = reportInSpaceA ? [makeReport([SPACE_A])] : []
                    return [200, { count: results.length, next: null, previous: null, results }]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
            },
            delete: {
                '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => {
                    reportInSpaceA = false
                    return [204, null]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

        const overviewLogic = spaceOverviewLogic({ spaceId: SPACE_A })
        overviewLogic.mount()
        logic = reportSpacesDialogLogic()
        logic.mount()
        try {
            await expectLogic(overviewLogic).toFinishAllListeners()
            expect(overviewLogic.values.recentReports).toHaveLength(1)
            expect(overviewLogic.values.needsYouReports).toHaveLength(1)

            logic.actions.removeReportFromSpace(SPACE_A, makeReport([SPACE_A]))
            await expectLogic(logic).toFinishAllListeners()
            await expectLogic(overviewLogic).toFinishAllListeners()

            expect(overviewLogic.values.recentReports).toEqual([])
            expect(overviewLogic.values.needsYouReports).toEqual([])
        } finally {
            overviewLogic.unmount()
        }
    })

    it.each<[string, 'active' | 'gateOff' | 'teamChanged', boolean]>([
        ['reports one error toast when the gate and team are still active', 'active', true],
        ['stays silent when the spaces gate turned off', 'gateOff', false],
        ['stays silent when the active team changed', 'teamChanged', false],
    ])(
        'after closing the dialog during a partly failed membership save, %s',
        async (_label, stateAtSettlement, expectToast) => {
            let resolvePost!: (value: [number, Record<string, any>]) => void
            const postPromise = new Promise<[number, Record<string, any>]>((resolve) => {
                resolvePost = resolve
            })
            const toastErrorSpy = jest.spyOn(toast, 'error').mockReturnValue('toast-id')

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/reports/available_reviewers': {},
                    '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace(SPACE_A, 'Checkout', 0)],
                },
                delete: {
                    '/api/projects/:team_id/signals/spaces/:id/reports/:report_id/': () => [204, null],
                },
                post: {
                    '/api/projects/:team_id/signals/spaces/:id/reports/': () => postPromise,
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], FLAGS_ON)

            logic = reportSpacesDialogLogic()
            logic.mount()
            try {
                logic.actions.openDialog(makeReport([SPACE_A]), 'inbox_row')
                logic.actions.toggleSpace(SPACE_A)
                logic.actions.toggleSpace(SPACE_B)
                logic.actions.saveReportSpaces()
                logic.actions.closeDialog()

                if (stateAtSettlement === 'gateOff') {
                    featureFlagLogic.actions.setFeatureFlags([], {
                        ...FLAGS_ON,
                        [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                    })
                } else if (stateAtSettlement === 'teamChanged') {
                    teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: MOCK_DEFAULT_TEAM.id + 1 })
                }

                resolvePost([500, { detail: 'Billing space write failed.' }])
                await expectLogic(logic).toFinishAllListeners()

                if (expectToast) {
                    expect(toastErrorSpy).toHaveBeenCalledTimes(1)
                    expect(toastErrorSpy).toHaveBeenCalledWith({
                        title: "Couldn't update all spaces for this report",
                        description: 'Billing space write failed.',
                    })
                } else {
                    expect(toastErrorSpy).not.toHaveBeenCalled()
                }
            } finally {
                toastErrorSpy.mockRestore()
            }
        }
    )
})
