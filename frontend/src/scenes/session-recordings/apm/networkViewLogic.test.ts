import { performanceEventDataLogic } from 'scenes/session-recordings/apm/performanceEventDataLogic'

import { initKeaTests } from '~/test/init'
import { PerformanceEvent } from '~/types'

import { networkViewLogic } from './networkViewLogic'

const mockPageEvents = [
    {
        uuid: 'navigation',
        name: 'https://example.com/checkout',
        entry_type: 'navigation',
        initiator_type: 'navigation',
        start_time: 0,
        response_end: 1200,
        load_event_end: 2410,
        timestamp: 1000,
    },
    {
        uuid: 'chunk-3',
        name: 'https://example.com/js/defer/chunk-3.js',
        entry_type: 'resource',
        initiator_type: 'script',
        start_time: 70,
        response_end: 656,
        timestamp: 1070,
    },
    {
        uuid: 'chunk-23',
        name: 'https://example.com/js/defer/chunk-23.js',
        entry_type: 'resource',
        initiator_type: 'script',
        start_time: 70,
        response_end: 2400,
        timestamp: 1070,
    },
    {
        uuid: 'cached',
        name: 'https://example.com/js/defer/cached.js',
        entry_type: 'resource',
        initiator_type: 'script',
        start_time: 80,
        response_end: 85,
        timestamp: 1080,
    },
] as unknown as PerformanceEvent[]

jest.mock('scenes/session-recordings/player/sessionRecordingDataCoordinatorLogic', () => {
    const { actions, kea, path, reducers } = jest.requireActual('kea')
    return {
        sessionRecordingDataCoordinatorLogic: kea([
            path(['test', 'sessionRecordingDataCoordinatorLogic']),
            actions({
                loadSnapshots: true,
                maybeLoadRecordingMeta: true,
            }),
            reducers({
                sessionPlayerData: [{} as unknown, {}],
                sessionPlayerMetaData: [null as unknown, {}],
                snapshotsLoading: [false, {}],
                sessionPlayerMetaDataLoading: [false, {}],
                start: [null as unknown, {}],
            }),
        ]),
    }
})

jest.mock('scenes/session-recordings/apm/performanceEventDataLogic', () => {
    const { actions, kea, path, reducers } = jest.requireActual('kea')
    return {
        performanceEventDataLogic: kea([
            path(['test', 'performanceEventDataLogic']),
            actions({
                setAllPerformanceEvents: (events: unknown) => ({ events }),
            }),
            reducers({
                allPerformanceEvents: [
                    [],
                    {
                        setAllPerformanceEvents: (_: unknown, { events }: { events: unknown }) => events,
                    },
                ],
                sizeBreakdown: [{}, {}],
            }),
        ]),
    }
})

describe('networkViewLogic', () => {
    beforeEach(() => {
        initKeaTests()
    })

    it('positions bars against the latest end time on the page, not the last request to start', () => {
        const logic = networkViewLogic({ sessionRecordingId: 'test' })
        logic.mount()
        ;(
            performanceEventDataLogic({ key: 'test', sessionRecordingId: 'test' }) as any
        ).actions.setAllPerformanceEvents(mockPageEvents)

        const [navigation, chunk3, chunk23, cached] = logic.values.currentPage

        expect(logic.values.rangeEnd).toEqual(2410)
        expect(logic.values.positionPercentagesFor(navigation)).toEqual({
            startPercentage: '0%',
            widthPercentage: '100%',
        })
        expect(parseFloat(logic.values.positionPercentagesFor(chunk3)!.startPercentage)).toBeCloseTo(2.9, 1)
        expect(parseFloat(logic.values.positionPercentagesFor(chunk3)!.widthPercentage)).toBeCloseTo(24.3, 1)
        expect(parseFloat(logic.values.positionPercentagesFor(chunk23)!.widthPercentage)).toBeCloseTo(96.7, 1)
        expect(parseFloat(logic.values.positionPercentagesFor(cached)!.widthPercentage)).toBeCloseTo(0.2, 1)
    })
})
