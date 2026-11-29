import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { scannerObservationStatsLogic } from './scannerObservationStatsLogic'

const statsBody = (inFlight: number): Record<string, unknown> => ({
    status_counts: { total: 1, succeeded: 0, failed: 0, ineligible: 0, in_flight: inFlight, success_rate: null },
    coverage: { recent_sessions: 0, total_sessions: 0, recent_days: 14 },
    available_tags: [],
    labels: { version_markers: [] },
})

describe('scannerObservationStatsLogic', () => {
    let statsRequests: URL[]
    let inFlight: number
    let observeSpy: jest.Mock

    beforeEach(() => {
        statsRequests = []
        inFlight = 0
        observeSpy = jest.fn(() => [202, { workflow_id: 'wf-test' }])
        useMocks({
            get: {
                '/api/projects/:team/vision/scanners/:id/observations/stats/': ({ request }) => {
                    statsRequests.push(new URL(request.url))
                    return [200, statsBody(inFlight)]
                },
            },
            post: {
                '/api/projects/:team/vision/scanners/:id/observe/': observeSpy,
            },
        })
        initKeaTests()
        router.actions.push(urls.replayVision('sid'))
    })

    it('requests stats with the table filters the URL carries, without the table mounted', async () => {
        router.actions.push(urls.replayVision('sid'), {
            tab: 'overview',
            status: 'failed',
            recording_subject: 'acme',
            sort: 'version',
            page: 2,
        })
        const logic = scannerObservationStatsLogic({ id: 'sid' })
        logic.mount()
        try {
            await expectLogic(logic).toFinishAllListeners()
            expect(statsRequests).toHaveLength(1)
            expect(Object.fromEntries(statsRequests[0].searchParams.entries())).toEqual({
                status: 'failed',
                recording_subject: 'acme',
                recent_days: '14',
            })

            statsRequests = []
            router.actions.push(urls.replayVision('sid'), { tab: 'overview', recording_subject: 'acme' })
            await expectLogic(logic).toFinishAllListeners()
            expect(statsRequests).toHaveLength(1)
            expect(Object.fromEntries(statsRequests[0].searchParams.entries())).toEqual({
                recording_subject: 'acme',
                recent_days: '14',
            })

            statsRequests = []
            router.actions.push(urls.replayVision('sid'), { tab: 'alerts', recording_subject: 'acme' })
            await expectLogic(logic).toFinishAllListeners()
            expect(statsRequests).toHaveLength(0)
        } finally {
            logic.unmount()
        }
    })

    it('polls while scans are in flight, stops once none are, and stops on unmount', async () => {
        // toFinishAllListeners hangs under fake timers (msw resolves responses on the clock),
        // so the whole test advances fake time instead, which also flushes microtasks.
        jest.useFakeTimers()
        const logic = scannerObservationStatsLogic({ id: 'sid' })
        try {
            inFlight = 1
            logic.mount()
            await jest.advanceTimersByTimeAsync(100)
            expect(statsRequests).toHaveLength(1)

            await jest.advanceTimersByTimeAsync(3_000)
            expect(statsRequests).toHaveLength(2)

            inFlight = 0
            await jest.advanceTimersByTimeAsync(3_000)
            expect(statsRequests).toHaveLength(3)
            await jest.advanceTimersByTimeAsync(9_000)
            expect(statsRequests).toHaveLength(3)

            inFlight = 1
            logic.actions.loadObservationStats()
            await jest.advanceTimersByTimeAsync(100)
            expect(statsRequests).toHaveLength(4)
            logic.unmount()
            await jest.advanceTimersByTimeAsync(9_000)
            expect(statsRequests).toHaveLength(4)
        } finally {
            jest.useRealTimers()
        }
    })

    describe('triggerOnDemandObservation', () => {
        it.each([
            { name: 'empty string', id: 'abc-123', input: '' },
            { name: 'whitespace only', id: 'abc-123', input: '   ' },
            { name: 'unsaved scanner', id: 'new', input: '019a3f47-8c2d' },
        ])('bails on $name without calling the API', async ({ id, input }) => {
            const logic = scannerObservationStatsLogic({ id })
            logic.mount()
            try {
                await expectLogic(logic, () => logic.actions.triggerOnDemandObservation(input)).toDispatchActions([
                    'triggerOnDemandObservationFailure',
                ])
                expect(logic.values.triggeringOnDemandObservation).toBe(false)
                expect(observeSpy).not.toHaveBeenCalled()
            } finally {
                logic.unmount()
            }
        })

        it('holds the poll open and refreshes the stats once the scan starts', async () => {
            const logic = scannerObservationStatsLogic({ id: 'sid' })
            logic.mount()
            try {
                await expectLogic(logic).toFinishAllListeners()
                statsRequests = []
                await expectLogic(logic, () => logic.actions.triggerOnDemandObservation(' sess-1 ', true))
                    .toDispatchActions(['triggerOnDemandObservationSuccess'])
                    .toFinishAllListeners()
                expect(observeSpy).toHaveBeenCalledTimes(1)
                expect(logic.values).toMatchObject({
                    triggeringOnDemandObservation: false,
                    onDemandObservationSuccessCount: 1,
                })
                // Without the grace window the new row, inserted moments later, is never polled in.
                expect(logic.values.pollUntil).toBeGreaterThan(Date.now())
                expect(statsRequests).toHaveLength(1)
            } finally {
                logic.unmount()
            }
        })
    })
})
