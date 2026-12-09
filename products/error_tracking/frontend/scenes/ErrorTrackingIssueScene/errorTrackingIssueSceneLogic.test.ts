import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { ErrorTrackingFingerprint } from 'lib/components/Errors/types'
import type { ErrorEventType } from 'lib/components/Errors/types'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import type { ErrorTrackingRelationalIssue } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import { eventsSourceLogic } from '../../components/EventsTable/eventsSourceLogic'
import { issueActionsLogic } from '../../components/IssueActions/issueActionsLogic'
import { errorTrackingIssueSceneLogic, toErrorTrackingIssueSummary } from './errorTrackingIssueSceneLogic'
import { issueRecordingFilterLogic } from './issueRecordingFilterLogic'
import { linkedReportsLogic } from './linkedReportsLogic'

const VALID_ISSUE_ID = '01890a1b-2c3d-4e4f-8a9b-0c1d2e3f4a5b'
const OTHER_ISSUE_ID = '01890a1b-2c3d-4e4f-8a9b-0c1d2e3f4a5c'
const ISSUE: ErrorTrackingRelationalIssue = {
    id: VALID_ISSUE_ID,
    name: 'TypeError',
    description: 'Something broke',
    assignee: null,
    status: 'active',
    severity: 'low',
    first_seen: '2026-01-01T00:00:00Z',
}

const makeFingerprints = (fingerprint: string = 'fp-1'): ErrorTrackingFingerprint[] => [
    { fingerprint, issue_id: VALID_ISSUE_ID, created_at: '2026-01-01T00:00:00Z' },
]

describe('errorTrackingIssueSceneLogic', () => {
    let logic: ReturnType<typeof errorTrackingIssueSceneLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                '/api/environments/:team_id/error_tracking/issues/:id/': ISSUE,
                '/api/environments/:team_id/error_tracking/issues/:id/fingerprints/': [],
                // Fails by default, so every test in this file also proves the panel degrades quietly.
                '/api/projects/:team_id/signals/reports/': () => [500, { detail: 'ClickHouse is unhappy' }],
            },
            post: {
                '/api/environments/:team_id/query/': { results: [] },
            },
            patch: {
                '/api/projects/:team_id/error_tracking/issues/:id/': ISSUE,
            },
        })
        initKeaTests()
        logic = errorTrackingIssueSceneLogic({ id: VALID_ISSUE_ID })
        logic.mount()
    })

    afterEach(() => {
        logic?.unmount()
        jest.restoreAllMocks()
    })

    // The catch-all `/error-tracking/:id` route can capture a legacy settings slug. Without the
    // guard the scene fired every loader against a non-UUID id, spraying "issue_id must be a valid
    // UUID" toasts over a blank page.
    it.each(['symbol_sets', 'symbol-sets', 'settings', 'configuration'])(
        'marks a non-UUID id as invalid and skips the loaders (%s)',
        async (id) => {
            const scopedLogic = errorTrackingIssueSceneLogic({ id })
            await expectLogic(scopedLogic, () => {
                scopedLogic.mount()
            }).toNotHaveDispatchedActions(['loadIssue'])
            expect(scopedLogic.values.issueIdValid).toBe(false)
            scopedLogic.unmount()
        }
    )

    it('loads the issue when the id is a valid UUID', async () => {
        const scopedLogic = errorTrackingIssueSceneLogic({ id: VALID_ISSUE_ID })
        await expectLogic(scopedLogic, () => {
            scopedLogic.mount()
        }).toDispatchActions(['loadIssue'])
        expect(scopedLogic.values.issueIdValid).toBe(true)
        scopedLogic.unmount()
    })

    it('keeps the events query stable when the loaded fingerprints change', () => {
        logic.actions.loadIssueFingerprintsSuccess(makeFingerprints())
        const initialQuery = logic.values.eventsQuery
        const initialKey = logic.values.eventsQueryKey

        logic.actions.loadIssueFingerprintsSuccess(makeFingerprints('fp-2'))

        expect(logic.values.eventsQuery).toBe(initialQuery)
        expect(logic.values.eventsQueryKey).toBe(initialKey)
    })

    it('leaves linked reports empty and does not fail when the signals lookup errors', async () => {
        // Letting the loader reject would toast an error on every issue page during a signals outage.
        const reportsLogic = linkedReportsLogic({ issueId: VALID_ISSUE_ID })
        await expectLogic(reportsLogic).toDispatchActions(['loadLinkedReportsSuccess']).toMatchValues({
            linkedReports: [],
        })
    })

    it('changes the events query key when the search query changes', () => {
        const initialKey = logic.values.eventsQueryKey

        logic.actions.setSearchQuery('needle')

        expect(logic.values.eventsQueryKey).not.toBe(initialKey)
    })

    it('handles an empty initial event query result', async () => {
        await expectLogic(logic, () => {
            logic.actions.loadInitialEvent('2026-01-01T00:00:00Z')
        })
            .toDispatchActions(['loadInitialEventSuccess'])
            .toMatchValues({ initialEvent: null, initialEventLoading: false })
    })

    it('shows the last exception of the summary without a second query', async () => {
        const queryKinds: string[] = []
        logic.unmount()
        useMocks({
            post: {
                '/api/environments/:team_id/query/:kind/': async ({ request }) => {
                    const { query } = (await request.json()) as { query: { kind: string } }
                    queryKinds.push(query.kind)
                    return [
                        200,
                        {
                            results: [
                                {
                                    last_seen: '2026-01-02T00:00:00Z',
                                    last_event: {
                                        uuid: 'last-event',
                                        distinct_id: 'last-person',
                                        timestamp: '2026-01-02T00:00:00Z',
                                        properties: '{"$exception_list":[]}',
                                    },
                                    aggregations: { occurrences: 2, sessions: 2, users: 2, volume_buckets: [] },
                                },
                            ],
                        },
                    ]
                },
            },
        })
        const capture = jest.spyOn(posthog, 'capture')
        logic = errorTrackingIssueSceneLogic({ id: OTHER_ISSUE_ID })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadSummarySuccess']).toFinishAllListeners()

        expect(logic.values).toMatchObject({
            initialEvent: { uuid: 'last-event', properties: { $exception_list: [] } },
            selectedEvent: { uuid: 'last-event' },
            exceptionLoading: false,
        })
        expect(queryKinds).toEqual(['ErrorTrackingQuery'])
        const shownCaptures = (): unknown[][] =>
            capture.mock.calls.filter(([name]) => name === 'error_tracking_issue_exception_shown')
        expect(shownCaptures()).toEqual([])

        logic.actions.exceptionViewMounted()

        expect(shownCaptures()).toEqual([
            [
                'error_tracking_issue_exception_shown',
                { issue_id: OTHER_ISSUE_ID, duration_since_mount_ms: expect.any(Number) },
            ],
        ])
    })

    it('stops the exception loading state when an exception is selected before the initial event loads', async () => {
        let releaseQueries = (): void => {}
        const queriesReleased = new Promise<void>((resolve) => (releaseQueries = resolve))
        logic.unmount()
        useMocks({
            post: {
                '/api/environments/:team_id/query/:kind/': async () => {
                    await queriesReleased
                    return [200, { results: [] }]
                },
            },
        })
        logic = errorTrackingIssueSceneLogic({ id: OTHER_ISSUE_ID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadIssueSuccess'])
        expect(logic.values.exceptionLoading).toBe(true)

        logic.actions.selectEvent({ uuid: 'event-1', timestamp: '2026-01-02T00:00:00Z' } as ErrorEventType)

        expect(logic.values.exceptionLoading).toBe(false)
        releaseQueries()
        await expectLogic(logic).toFinishAllListeners()
    })

    it('allows the event selection to close', () => {
        const event = { uuid: 'event-1' } as ErrorEventType
        logic.actions.selectEvent(event)
        logic.actions.selectEvent(null)

        expect(logic.values.selectedEvent).toBeNull()
    })

    it('updates severity on the issue detail and persists it', async () => {
        await expectLogic(logic, () => {
            logic.actions.setIssue(ISSUE)
            logic.actions.updateSeverity('critical')
        })
            .toDispatchActions(['updateIssueSeverity'])
            .toMatchValues({ issue: expect.objectContaining({ severity: 'critical' }) })
    })

    it.each([
        {
            from: 'active' as const,
            fromTime: null,
            status: 'resolved' as const,
            resolvedUntil: 'new_release' as const,
            serverTime: '2026-01-02T03:04:05Z',
            expectedBody: { status: 'resolved', resolved_until: 'new_release' },
        },
        {
            from: 'resolved' as const,
            fromTime: '2026-01-01T00:00:00Z',
            status: 'active' as const,
            resolvedUntil: undefined,
            serverTime: null,
            expectedBody: { status: 'active' },
        },
    ])(
        'sends the mode and shows what the server returns after a change to $status',
        async ({ from, fromTime, status, resolvedUntil, serverTime, expectedBody }) => {
            const latestRelease = {
                id: 'release-b',
                version: '2.4.0',
                project: 'web',
                created_at: '2026-01-01T12:00:00Z',
            }
            let sentBody: unknown = null
            useMocks({
                patch: {
                    '/api/projects/:team_id/error_tracking/issues/:id/': async ({ request }) => {
                        sentBody = await request.json()
                        return [
                            200,
                            {
                                ...ISSUE,
                                status,
                                resolved_at: serverTime,
                                resolved_until: resolvedUntil ?? null,
                                latest_release: latestRelease,
                            },
                        ]
                    },
                },
            })
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.setIssue({ ...ISSUE, status: from, resolved_at: fromTime })

            logic.actions.updateStatus(status, resolvedUntil)

            await expectLogic(logic)
                .toDispatchActions([issueActionsLogic.actionTypes.issueStatusUpdated])
                .toFinishAllListeners()
            expect(sentBody).toEqual(expectedBody)
            expect(logic.values.issue).toMatchObject({
                status,
                resolved_at: serverTime,
                resolved_until: resolvedUntil ?? null,
                latest_release: latestRelease,
            })
        }
    )

    it('restores the persisted issue when a status change fails', async () => {
        const persisted = {
            ...ISSUE,
            status: 'resolved' as const,
            resolved_at: '2026-01-01T00:00:00Z',
            resolved_until: 'next_occurrence' as const,
        }
        useMocks({
            get: { '/api/environments/:team_id/error_tracking/issues/:id/': persisted },
            patch: { '/api/projects/:team_id/error_tracking/issues/:id/': () => [500, { detail: 'Server error' }] },
        })
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setIssue(persisted)

        logic.actions.updateStatus('resolved', 'new_release')

        await expectLogic(logic)
            .toDispatchActions([issueActionsLogic.actionTypes.mutationFailure, 'loadIssueSuccess'])
            .toFinishAllListeners()
        expect(logic.values.issue).toMatchObject({
            resolved_at: persisted.resolved_at,
            resolved_until: 'next_occurrence',
        })
    })

    it.each([
        {
            name: 'seen after a resolve until a new release',
            status: 'resolved' as const,
            resolvedUntil: 'new_release' as const,
            resolvedAt: '2026-01-02T00:00:00Z',
            expected: true,
        },
        {
            name: 'seen after a resolve until the next occurrence',
            status: 'resolved' as const,
            resolvedUntil: 'next_occurrence' as const,
            resolvedAt: '2026-01-02T00:00:00Z',
            expected: false,
        },
        {
            name: 'last seen before the resolve',
            status: 'resolved' as const,
            resolvedUntil: 'new_release' as const,
            resolvedAt: '2026-01-04T00:00:00Z',
            expected: false,
        },
        {
            name: 'resolved before the resolve time was recorded',
            status: 'resolved' as const,
            resolvedUntil: null,
            resolvedAt: null,
            expected: false,
        },
        { name: 'active', status: 'active' as const, resolvedUntil: null, resolvedAt: null, expected: false },
    ])(
        'flags an issue that is still seen after its resolve: $name',
        async ({ status, resolvedUntil, resolvedAt, expected }) => {
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.setIssue({ ...ISSUE, status, resolved_until: resolvedUntil, resolved_at: resolvedAt })
            logic.actions.setLastSeen('2026-01-03T00:00:00Z')

            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.stillSeenAfterResolve).toBe(expected)
        }
    )

    it('restores the persisted severity when an update fails', async () => {
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setIssue({ ...ISSUE, severity: 'critical' })
        const loadIssue = jest.spyOn(logic.actions, 'loadIssue')

        logic.actions.mutationFailure('updateIssueSeverity', new Error('Update failed'), 'another-issue')
        await expectLogic(logic).toFinishAllListeners()
        expect(loadIssue).not.toHaveBeenCalled()

        await expectLogic(logic, () => {
            logic.actions.mutationFailure('updateIssueSeverity', new Error('Update failed'), VALID_ISSUE_ID)
        })
            .toDispatchActions(['loadIssueSuccess'])
            .toMatchValues({ issue: expect.objectContaining({ severity: 'low' }) })
        expect(loadIssue).toHaveBeenCalledTimes(1)
    })

    it('reloads only the issue that was split, with both of its exception lists', async () => {
        // The issue page lists the issue events query, and the notebook widget lists the plain events query.
        const lists = [
            eventsSourceLogic({ query: logic.values.issueEventsQuery, queryKey: logic.values.issueEventsQueryKey }),
            eventsSourceLogic({ query: logic.values.eventsQuery, queryKey: logic.values.eventsQueryKey }),
        ]
        lists.forEach((list) => list.mount())
        await expectLogic(logic).toFinishAllListeners()
        const loadIssue = jest.spyOn(logic.actions, 'loadIssue')
        const listReloads = lists.map((list) => jest.spyOn(list.actions, 'loadData'))

        logic.actions.splitIssueSuccess('another-issue', [])
        issueActionsLogic().actions.mutationSuccess('mergeIssues', VALID_ISSUE_ID)
        await expectLogic(logic).toFinishAllListeners()
        expect(loadIssue).not.toHaveBeenCalled()
        listReloads.forEach((listReload) => expect(listReload).not.toHaveBeenCalled())

        await expectLogic(logic, () => {
            logic.actions.splitIssueSuccess(VALID_ISSUE_ID, [])
        }).toDispatchActions(['loadIssue'])
        expect(loadIssue).toHaveBeenCalledTimes(1)
        listReloads.forEach((listReload) => expect(listReload).toHaveBeenCalledWith('force_blocking'))
        lists.forEach((list) => list.unmount())
    })

    it('keeps the recording filter in the URL', () => {
        const recordingFilter = issueRecordingFilterLogic({ issueId: VALID_ISSUE_ID })

        router.actions.push(urls.errorTrackingIssue(VALID_ISSUE_ID), { onlyWithRecording: true })
        expect(recordingFilter.values.onlyWithRecording).toBe(true)

        recordingFilter.actions.setOnlyWithRecording(false)
        expect(router.values.searchParams).not.toHaveProperty('onlyWithRecording')

        recordingFilter.actions.setOnlyWithRecording(true)
        expect(router.values.searchParams).toMatchObject({ onlyWithRecording: true })
    })

    it('keeps stable first and last event IDs in the issue summary', () => {
        expect(
            toErrorTrackingIssueSummary({
                first_seen: '2026-01-01T00:00:00Z',
                last_seen: '2026-01-02T00:00:00Z',
                first_event: {
                    uuid: 'first-event',
                    distinct_id: 'first-person',
                    timestamp: '2026-01-01T00:00:00Z',
                    properties: '{}',
                },
                last_event: {
                    uuid: 'last-event',
                    distinct_id: 'last-person',
                    timestamp: '2026-01-02T00:00:00Z',
                    properties: '{}',
                },
                aggregations: { occurrences: 2, sessions: 2, users: 2, volume_buckets: [] },
            })
        ).toEqual({
            first_seen: '2026-01-01T00:00:00Z',
            last_seen: '2026-01-02T00:00:00Z',
            first_event_uuid: 'first-event',
            last_event_uuid: 'last-event',
            aggregations: { occurrences: 2, sessions: 2, users: 2, volume_buckets: [] },
        })
    })

    // A malformed `timestamp` URL param used to be stored and fed to getNarrowDateRange, where
    // dayjs().toISOString() threw a RangeError and crashed the whole scene on mount. It must now
    // be ignored so the scene falls back to the valid server-provided timestamp.
    it.each(['not-a-date', 'undefined', '2026-01-02T03%3A04%3A05'])(
        'ignores a malformed initial event timestamp (%s)',
        (bad) => {
            logic.actions.setInitialEventTimestamp(bad)
            expect(logic.values.initialEventTimestamp).toBeNull()

            // A valid timestamp (as the server's last_seen provides) is still accepted afterwards.
            logic.actions.setInitialEventTimestamp('2026-01-02T03:04:05Z')
            expect(logic.values.initialEventTimestamp).toBe('2026-01-02T03:04:05Z')
        }
    )
})
