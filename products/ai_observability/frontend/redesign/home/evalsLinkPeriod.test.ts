import { evalsLinkPeriod } from './evalsLinkPeriod'

describe('evalsLinkPeriod', () => {
    test.each([
        {
            name: 'an hourly period is its exact instants in UTC',
            overview: { start: '2026-10-21T06:30:00-04:00', end: '2026-10-22T06:30:00-04:00', interval: 'hour' },
            expected: { date_from: '2026-10-21T10:30:00Z', date_to: '2026-10-22T10:30:00Z' },
        },
        {
            name: 'a daily period is the project days it covers, the exclusive end excluded',
            overview: { start: '2026-10-16T00:00:00+05:30', end: '2026-10-23T00:00:00+05:30', interval: 'day' },
            expected: { date_from: '2026-10-16', date_to: '2026-10-22' },
        },
        {
            name: 'a custom range that ends just before midnight keeps its last day',
            overview: { start: '2026-11-25T00:00:00Z', end: '2026-11-30T23:59:59Z', interval: 'day' },
            expected: { date_from: '2026-11-25', date_to: '2026-11-30' },
        },
    ] as const)('$name', ({ overview, expected }) => {
        expect(evalsLinkPeriod(overview)).toEqual(expected)
    })
})
