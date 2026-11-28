import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { parseCsvParam, parseNumericParam, parseSortParam } from '../utils/urlParams'
import { ObservationVerdictValue } from './replayScannerLogic'
import {
    buildObservationListParams,
    ObservationStatusValue,
    ObservationTriggeredByValue,
    scannerObservationsLogic,
} from './scannerObservationsLogic'
import { observationsDrilldownSearchParams } from './scannerOverviewLogic'
import { ReplayScanner } from './types'

describe('scannerObservationsLogic', () => {
    let logic: ReturnType<typeof scannerObservationsLogic.build>
    let observeSpy: jest.Mock
    let retrySpy: jest.Mock

    beforeEach(() => {
        observeSpy = jest.fn(() => [202, { workflow_id: 'wf-test' }])
        retrySpy = jest.fn(() => [202, { workflow_id: 'wf-retry' }])
        useMocks({
            get: {
                '/api/projects/:team/vision/scanners/:id/': () => [404, {}],
                '/api/projects/:team/vision/scanners/:id/observations/': { results: [] },
                '/api/projects/:team/vision/scanners/:id/observations/stats/': {
                    status_counts: { total: 0, succeeded: 0, failed: 0, ineligible: 0, in_flight: 0 },
                    coverage: { recent_sessions: 0, total_sessions: 0, recent_days: 14 },
                    available_tags: [],
                },
            },
            post: {
                '/api/projects/:team/vision/scanners/:id/observe/': observeSpy,
                '/api/projects/:team/vision/observations/:id/retry/': retrySpy,
            },
        })
        localStorage.clear()
        sessionStorage.clear()
        initKeaTests()
        logic = scannerObservationsLogic({ id: 'new' })
        logic.mount()
    })

    afterEach(() => {
        logic?.unmount()
    })

    describe('buildObservationListParams', () => {
        const monitorScanner = { scanner_type: 'monitor' } as ReplayScanner
        const scorerScanner = { scanner_type: 'scorer' } as ReplayScanner
        const classifierScanner = { scanner_type: 'classifier' } as ReplayScanner
        const emptyValues = {
            observationStatusFilter: [] as ObservationStatusValue[],
            observationTriggeredByFilter: [] as ObservationTriggeredByValue[],
            observationVerdictFilter: [] as ObservationVerdictValue[],
            observationTagFilter: [] as string[],
            observationMinScoreFilter: null as number | null,
            observationMaxScoreFilter: null as number | null,
            observationSubjectFilter: '',
            observationDateFrom: null as string | null,
            observationDateTo: null as string | null,
            observationBackfillFilter: null as string | null,
            observationVariantFilter: null as string | null,
            observationWatchGroupFilter: null as string | null,
            observationWatchCategoryFilter: null as string | null,
            observationsSort: null,
            scanner: null,
        }

        it('returns empty params when no filters, sort, or pagination', () => {
            expect(buildObservationListParams({ ...emptyValues })).toEqual({})
        })

        it('passes the backfill filter as backfill_id', () => {
            expect(buildObservationListParams({ ...emptyValues, observationBackfillFilter: 'bf-1' })).toEqual({
                backfill_id: 'bf-1',
            })
        })

        it('passes limit and offset only when offset is positive', () => {
            expect(buildObservationListParams({ ...emptyValues }, 50, 0)).toEqual({ limit: 50 })
            expect(buildObservationListParams({ ...emptyValues }, 50, 100)).toEqual({ limit: 50, offset: 100 })
        })

        it('CSV-joins each filter array', () => {
            const params = buildObservationListParams({
                ...emptyValues,
                observationStatusFilter: ['failed', 'succeeded'],
                observationTriggeredByFilter: ['on_demand'],
                observationVerdictFilter: ['yes', 'inconclusive'],
                observationTagFilter: ['onboarding', 'support'],
            })
            expect(params.status).toBe('failed,succeeded')
            expect(params.triggered_by).toBe('on_demand')
            expect(params.verdict).toBe('yes,inconclusive')
            expect(params.tags).toBe('onboarding,support')
        })

        it('passes score bounds only when set, including a zero bound', () => {
            expect(buildObservationListParams({ ...emptyValues, observationMinScoreFilter: 7 })).toEqual({
                min_score: 7,
            })
            expect(
                buildObservationListParams({
                    ...emptyValues,
                    observationMinScoreFilter: 0,
                    observationMaxScoreFilter: 3.5,
                })
            ).toEqual({ min_score: 0, max_score: 3.5 })
        })

        it('passes date range only when set', () => {
            const params = buildObservationListParams({
                ...emptyValues,
                observationDateFrom: '-7d',
                observationDateTo: '2026-07-01',
            })
            expect(params).toEqual({ date_from: '-7d', date_to: '2026-07-01' })
        })

        it.each<[ReplayScanner, string]>([
            [scorerScanner, 'result_score'],
            [monitorScanner, 'result_verdict'],
        ])('maps Result column for %p to %s', (scanner, expected) => {
            const params = buildObservationListParams({
                ...emptyValues,
                scanner,
                observationsSort: { columnKey: 'result', order: 1 },
            })
            expect(params.order_by).toBe(expected)
        })

        it('omits order_by for Result column when scanner type has no sortable result', () => {
            const params = buildObservationListParams({
                ...emptyValues,
                scanner: classifierScanner,
                observationsSort: { columnKey: 'result', order: 1 },
            })
            expect(params.order_by).toBeUndefined()
        })

        it('prefixes order_by with a minus sign for descending sort', () => {
            const params = buildObservationListParams({
                ...emptyValues,
                observationsSort: { columnKey: 'created_at', order: -1 },
            })
            expect(params.order_by).toBe('-created_at')
        })

        it('maps version column to scanner_version', () => {
            const params = buildObservationListParams({
                ...emptyValues,
                observationsSort: { columnKey: 'version', order: 1 },
            })
            expect(params.order_by).toBe('scanner_version')
        })

        it('passes recording_subject trimmed when set', () => {
            const params = buildObservationListParams({ ...emptyValues, observationSubjectFilter: '  acme  ' })
            expect(params.recording_subject).toBe('acme')
        })

        it('maps recording_subject column to recording_subject_email', () => {
            const params = buildObservationListParams({
                ...emptyValues,
                observationsSort: { columnKey: 'recording_subject', order: 1 },
            })
            expect(params.order_by).toBe('recording_subject_email')
        })
    })

    describe('parseSortParam', () => {
        it('returns null for empty/undefined inputs', () => {
            expect(parseSortParam(undefined)).toBeNull()
            expect(parseSortParam('')).toBeNull()
        })

        it('parses ascending and descending sort tokens', () => {
            expect(parseSortParam('result')).toEqual({ columnKey: 'result', order: 1 })
            expect(parseSortParam('-created_at')).toEqual({ columnKey: 'created_at', order: -1 })
        })

        it('returns null when only a minus sign is supplied', () => {
            expect(parseSortParam('-')).toBeNull()
        })
    })

    describe('parseCsvParam', () => {
        it('returns an empty array for empty/undefined inputs', () => {
            expect(parseCsvParam(undefined)).toEqual([])
            expect(parseCsvParam('')).toEqual([])
        })

        it('splits, trims, and drops empty values', () => {
            expect(parseCsvParam('a, b ,c,')).toEqual(['a', 'b', 'c'])
        })

        it('survives the router coercing a single numeric param to a number', () => {
            expect(parseCsvParam(2024)).toEqual(['2024'])
        })

        it('drops values outside the allowlist when one is given', () => {
            expect(parseCsvParam('banana,yes', ['yes', 'no'])).toEqual(['yes'])
        })
    })

    describe('parseNumericParam', () => {
        it.each([
            [undefined, null],
            // Number('') is 0, so an absent bound must be rejected before the cast.
            ['', null],
            ['   ', null],
            ['abc', null],
            ['0', 0],
            ['3.5', 3.5],
            [7, 7],
        ])('parses %p as %p', (input, expected) => {
            expect(parseNumericParam(input)).toBe(expected)
        })
    })

    it('mounts when the scanner id carries a url-pattern token', () => {
        const malformedLogic = scannerObservationsLogic({ id: 'abc)' })
        expect(() => malformedLogic.mount()).not.toThrow()
        malformedLogic.unmount()
    })

    describe('observationsPage / sort URL sync', () => {
        let scannedLogic: ReturnType<typeof scannerObservationsLogic.build>
        let observationRequests: URL[]

        beforeEach(() => {
            observationRequests = []
            useMocks({
                get: {
                    '/api/projects/:team/vision/scanners/:id/': () => [
                        200,
                        {
                            id: 'sid',
                            name: 'm',
                            scanner_type: 'monitor',
                            scanner_config: { prompt: 'p' },
                            sampling_rate: 1,
                            enabled: true,
                        },
                    ],
                    '/api/projects/:team/vision/scanners/:id/observations/': ({ request }) => {
                        observationRequests.push(new URL(request.url))
                        return [200, { results: [], count: 0 }]
                    },
                    '/api/projects/:team/vision/scanners/:id/observations/stats/': {
                        status_counts: {
                            total: 0,
                            succeeded: 0,
                            failed: 0,
                            ineligible: 0,
                            in_flight: 0,
                            success_rate: null,
                        },
                        coverage: { recent_sessions: 0, total_sessions: 0, recent_days: 14 },
                        available_tags: [],
                        monitor: null,
                        classifier: null,
                        scorer: null,
                    },
                },
            })
            scannedLogic = scannerObservationsLogic({ id: 'sid' })
            scannedLogic.mount()
        })

        it('loads rows only when the table opens and preserves filters across tab changes', async () => {
            await expectLogic(scannedLogic).toFinishAllListeners()
            expect(observationRequests).toHaveLength(0)
            expect(scannedLogic.values.observationStatsApi).not.toBeNull()

            await expectLogic(scannedLogic, () => {
                router.actions.push(urls.replayVision('sid'), {
                    tab: 'configuration',
                    status: 'failed',
                    sort: 'created_at',
                })
            }).toFinishAllListeners()
            expect(observationRequests).toHaveLength(0)

            await expectLogic(scannedLogic, () =>
                scannedLogic.actions.setObservationsActive(true)
            ).toFinishAllListeners()
            expect(observationRequests).toHaveLength(1)
            expect(observationRequests[0].searchParams.get('status')).toBe('failed')
            expect(observationRequests[0].searchParams.get('order_by')).toBe('created_at')

            await expectLogic(scannedLogic, () => scannedLogic.actions.refreshObservations()).toFinishAllListeners()
            expect(observationRequests).toHaveLength(2)

            await expectLogic(scannedLogic, () => {
                scannedLogic.actions.setObservationsActive(false)
                scannedLogic.actions.refreshObservations()
                scannedLogic.actions.setObservationStatusFilter(['succeeded'])
            }).toFinishAllListeners()
            expect(observationRequests).toHaveLength(2)

            await expectLogic(scannedLogic, () =>
                scannedLogic.actions.setObservationsActive(true)
            ).toFinishAllListeners()
            expect(observationRequests).toHaveLength(3)
            expect(observationRequests[2].searchParams.get('status')).toBe('succeeded')
            expect(observationRequests[2].searchParams.get('order_by')).toBe('created_at')
        })

        afterEach(() => {
            scannedLogic?.unmount()
        })

        it.each([
            ['status', (l: typeof scannedLogic) => l.actions.setObservationStatusFilter(['failed'])],
            ['backfill', (l: typeof scannedLogic) => l.actions.setObservationBackfillFilter('backfill-1')],
            ['variant', (l: typeof scannedLogic) => l.actions.setObservationVariantFilter('variant-1')],
            ['watch group', (l: typeof scannedLogic) => l.actions.setObservationWatchGroupFilter('group-1')],
        ])('changing the %s filter resets the page to 1', async (_, applyFilter) => {
            scannedLogic.actions.setObservationsPage(5)
            expect(scannedLogic.values.observationsPage).toBe(5)
            await expectLogic(scannedLogic, () => {
                applyFilter(scannedLogic)
            }).toMatchValues({ observationsPage: 1 })
        })

        it('changing sort resets page back to 1', async () => {
            scannedLogic.actions.setObservationsPage(3)
            await expectLogic(scannedLogic, () => {
                scannedLogic.actions.setObservationsSort({ columnKey: 'created_at', order: 1 })
            }).toMatchValues({ observationsPage: 1 })
        })

        it('writes non-default state into the URL search params', async () => {
            await expectLogic(scannedLogic, () => {
                scannedLogic.actions.setObservationStatusFilter(['failed', 'succeeded'])
                scannedLogic.actions.setObservationsPage(3)
            }).toFinishAllListeners()
            expect(router.values.searchParams.status).toBe('failed,succeeded')
            expect(String(router.values.searchParams.page)).toBe('3')
        })

        it('round-trips score bounds through the URL without swapping min and max', async () => {
            await expectLogic(scannedLogic, () => {
                scannedLogic.actions.setObservationScoreRange(3, 8)
            }).toFinishAllListeners()
            expect(String(router.values.searchParams.min_score)).toBe('3')
            expect(String(router.values.searchParams.max_score)).toBe('8')

            router.actions.push(urls.replayVision('sid'), { min_score: 7, max_score: 9 })
            await expectLogic(scannedLogic).toFinishAllListeners()
            expect(scannedLogic.values.observationMinScoreFilter).toBe(7)
            expect(scannedLogic.values.observationMaxScoreFilter).toBe(9)
        })

        it('drops default state from the URL', async () => {
            await expectLogic(scannedLogic, () => {
                scannedLogic.actions.setObservationsPage(1)
                scannedLogic.actions.setObservationsSort({ columnKey: 'created_at', order: -1 })
            }).toFinishAllListeners()
            expect(router.values.searchParams.page).toBeUndefined()
            expect(router.values.searchParams.sort).toBeUndefined()
        })
    })

    describe('triggerOnDemandObservation', () => {
        it.each([
            { name: 'empty string', input: '' },
            { name: 'whitespace only', input: '   ' },
        ])('bails on $name session ID without calling the API', async ({ input }) => {
            const persisted = scannerObservationsLogic({ id: 'abc-123' })
            persisted.mount()
            try {
                await expectLogic(persisted, () =>
                    persisted.actions.triggerOnDemandObservation(input)
                ).toDispatchActions(['triggerOnDemandObservationFailure'])
                expect(persisted.values.triggeringOnDemandObservation).toBe(false)
                expect(observeSpy).not.toHaveBeenCalled()
            } finally {
                persisted.unmount()
            }
        })

        it('bails when scanner ID is new (unsaved scanner)', async () => {
            await expectLogic(logic, () => logic.actions.triggerOnDemandObservation('019a3f47-8c2d')).toDispatchActions(
                ['triggerOnDemandObservationFailure']
            )
            expect(logic.values.triggeringOnDemandObservation).toBe(false)
            expect(observeSpy).not.toHaveBeenCalled()
        })
    })

    describe('retrying failed observations', () => {
        it('retryObservation hits the endpoint and re-arms the poll window for the replacement row', async () => {
            const persisted = scannerObservationsLogic({ id: 'abc-123' })
            persisted.mount()
            try {
                await expectLogic(persisted, () => persisted.actions.retryObservation('obs-1')).toDispatchActions([
                    'retryObservationSuccess',
                ])
                expect(retrySpy).toHaveBeenCalledTimes(1)
                expect(persisted.values.retryingObservationIds).toEqual([])
                // Without the grace window the replacement row, inserted moments later, is never polled in.
                expect(persisted.values.pollUntil).toBeGreaterThan(Date.now())
            } finally {
                persisted.unmount()
            }
        })
    })

    describe('background polling', () => {
        it('background reloads stay silent so the table stays interactable, foreground loads do not', () => {
            const persisted = scannerObservationsLogic({ id: 'abc-123' })
            persisted.mount()
            try {
                // The initial foreground load (also manual refresh, filter/sort/pagination) shows the overlay.
                persisted.actions.setObservationsActive(true)
                expect(persisted.values.observationsLoading).toBe(true)

                persisted.actions.loadObservationsSuccess([], 0)
                expect(persisted.values.observationsLoading).toBe(false)

                // The 3s in-flight poll reloads in the background — no overlay, so rows update in place.
                persisted.actions.loadObservations(true)
                expect(persisted.values.observationsLoading).toBe(false)

                // A foreground reload still shows it — proving the silent case isn't just a no-op action.
                persisted.actions.loadObservations()
                expect(persisted.values.observationsLoading).toBe(true)
            } finally {
                persisted.unmount()
            }
        })
    })

    describe('observations drill-down round-trip', () => {
        // Guards the URL contract between the Overview chart drill-down and this logic's urlToAction:
        // a param rename on either side breaks the drill-down silently.
        it('restores the drill-down search params into the observations table filters', async () => {
            const sidLogic = scannerObservationsLogic({ id: 'sid' })
            sidLogic.mount()
            try {
                const params = observationsDrilldownSearchParams({
                    day: '2026-05-04',
                    interval: 'day',
                    scannerType: 'monitor',
                })
                router.actions.push(urls.replayVision('sid'), params!)
                await expectLogic(sidLogic).toFinishAllListeners()
                expect(sidLogic.values.observationDateFrom).toBe('2026-05-04')
                expect(sidLogic.values.observationDateTo).toBe('2026-05-04')
                expect(sidLogic.values.observationVerdictFilter).toEqual(['yes'])
            } finally {
                sidLogic.unmount()
            }
        })

        // The Variants tab links each variant, and the unattributed row, into the list this way.
        it('restores a variant link and sends the variant to the list endpoint', async () => {
            const listSpy = jest.fn(() => [200, { results: [] }])
            useMocks({ get: { '/api/projects/:team/vision/scanners/:id/observations/': listSpy } })
            const sidLogic = scannerObservationsLogic({ id: 'sid' })
            sidLogic.mount()
            try {
                router.actions.push(urls.replayVision('sid'), { tab: 'observations', variant: '__unattributed__' })
                await expectLogic(sidLogic).toFinishAllListeners()
                expect(sidLogic.values.observationVariantFilter).toBe('__unattributed__')

                await expectLogic(sidLogic, () => sidLogic.actions.loadObservations()).toFinishAllListeners()
                const url = new URL((listSpy.mock.calls.at(-1) as any)[0].request.url)
                expect(url.searchParams.get('variant')).toBe('__unattributed__')
            } finally {
                sidLogic.unmount()
            }
        })
    })
})
