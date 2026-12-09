import { zoomedTimeRange } from './useTimeSeriesChart'

describe('zoomedTimeRange', () => {
    test.each([
        {
            name: "date labels stay dates and end on the last bucket's final day",
            labels: ['2026-11-01', '2026-11-02', '2026-11-03', '2026-11-04'],
            range: [1, 2],
            interval: undefined,
            expected: { from: '2026-11-02', to: '2026-11-03' },
        },
        {
            name: 'a final monthly bucket ends on its own last day',
            labels: ['2026-01-01', '2026-02-01', '2026-03-01'],
            range: [1, 2],
            interval: 'month',
            expected: { from: '2026-02-01', to: '2026-03-31' },
        },
        {
            name: 'a daily bucket ends at the next label, an hour late on the day the clocks go back',
            labels: ['2026-10-24T22:00:00Z', '2026-10-25T23:00:00Z', '2026-10-26T23:00:00Z'],
            range: [0, 0],
            interval: 'day',
            expected: { from: '2026-10-24T22:00:00.000Z', to: '2026-10-25T23:00:00.000Z' },
        },
        {
            name: 'a final monthly bucket that starts on the 31st ends in the next month',
            labels: ['2025-12-31T11:00:00Z', '2026-01-31T11:00:00Z'],
            range: [1, 1],
            interval: 'month',
            expected: { from: '2026-01-31T11:00:00.000Z', to: '2026-02-28T11:00:00.000Z' },
        },
        {
            name: 'the last bucket ends one step later',
            labels: ['2026-11-01T00:00:00Z', '2026-11-01T01:00:00Z', '2026-11-01T02:00:00Z'],
            range: [1, 2],
            interval: undefined,
            expected: { from: '2026-11-01T01:00:00.000Z', to: '2026-11-01T03:00:00.000Z' },
        },
        {
            name: 'a final daily bucket ends at the next local midnight on the day the clocks go back',
            labels: ['2026-10-23T22:00:00Z', '2026-10-24T22:00:00Z'],
            range: [1, 1],
            interval: 'day',
            timezone: 'Europe/Berlin',
            expected: { from: '2026-10-24T22:00:00.000Z', to: '2026-10-25T23:00:00.000Z' },
        },
        {
            name: 'a final monthly bucket ends at the start of the next local month',
            labels: ['2026-01-31T11:00:00Z'],
            range: [0, 0],
            interval: 'month',
            timezone: 'Pacific/Auckland',
            expected: { from: '2026-01-31T11:00:00.000Z', to: '2026-02-28T11:00:00.000Z' },
        },
    ])('$name', ({ labels, range: [start, end], interval, timezone, expected }) => {
        expect(zoomedTimeRange(labels, start, end, interval, timezone)).toEqual(expected)
    })
})
