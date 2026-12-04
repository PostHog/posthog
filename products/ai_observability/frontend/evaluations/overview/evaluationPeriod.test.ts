import { dayjs } from 'lib/dayjs'

import { OVERVIEW_MAX_DAYS, overviewPeriod } from './evaluationPeriod'

const NOW = dayjs.utc('2026-10-22T10:30:15Z')

describe('overviewPeriod', () => {
    // Clipped ranges such as "mStart" read the clock themselves rather than the `now` they are given.
    beforeEach(() => {
        jest.useFakeTimers().setSystemTime(NOW.toDate())
    })

    afterEach(() => {
        jest.useRealTimers()
    })

    test.each([
        {
            name: 'last 7 days is the 7 whole days ending today',
            range: { dateFrom: '-7d', dateTo: null },
            expected: { dateFrom: '2026-10-16', dateTo: '2026-10-22', days: 7 },
        },
        {
            name: 'last 2 weeks is the 14 whole days ending today',
            range: { dateFrom: '-2w', dateTo: null },
            expected: { dateFrom: '2026-10-09', dateTo: '2026-10-22', days: 14 },
        },
        {
            name: 'last 90 days fits the backend limit',
            range: { dateFrom: '-90d', dateTo: null },
            expected: { dateFrom: '2026-07-25', dateTo: '2026-10-22', days: OVERVIEW_MAX_DAYS },
        },
        {
            // Clocks fall back on November 1, so these 90 days are 2161 hours long.
            name: '90 days across a daylight saving change fit the backend limit',
            range: { dateFrom: '2026-08-05', dateTo: '2026-11-02' },
            timezone: 'America/New_York',
            expected: { dateFrom: '2026-08-05', dateTo: '2026-11-02', days: OVERVIEW_MAX_DAYS },
        },
        {
            name: 'last 24 hours is exact instants up to the current minute',
            range: { dateFrom: '-24h', dateTo: null },
            expected: { dateFrom: '2026-10-21T10:30:00Z', dateTo: '2026-10-22T10:30:00Z', days: 1 },
        },
        {
            name: 'exact instants an evaluation links back with stay exact',
            range: { dateFrom: '2026-10-21T10:30:00Z', dateTo: '2026-10-22T10:30:00Z' },
            expected: { dateFrom: '2026-10-21T10:30:00Z', dateTo: '2026-10-22T10:30:00Z', days: 1 },
        },
        {
            name: 'this month is whole days from its first day',
            range: { dateFrom: 'mStart', dateTo: null },
            expected: { dateFrom: '2026-10-01', dateTo: '2026-10-22', days: 22 },
        },
        {
            name: 'yesterday is that whole day',
            range: { dateFrom: '-1dStart', dateTo: '-1dEnd' },
            expected: { dateFrom: '2026-10-21', dateTo: '2026-10-21', days: 1 },
        },
        {
            name: 'last week starts on the first day of the project week',
            range: { dateFrom: '-1wStart', dateTo: '-1wEnd' },
            weekStartDay: 1,
            expected: { dateFrom: '2026-10-12', dateTo: '2026-10-18', days: 7 },
        },
        {
            name: 'a period over the backend limit keeps its real length',
            range: { dateFrom: '-180d', dateTo: null },
            expected: { dateFrom: '2026-04-26', dateTo: '2026-10-22', days: 180 },
        },
        { name: 'all time has no period', range: { dateFrom: 'all', dateTo: null }, expected: null },
    ])('$name', ({ range, timezone = 'UTC', weekStartDay = 0, expected }) => {
        expect(overviewPeriod(range, timezone, NOW, weekStartDay)).toEqual(expected)
    })
})
