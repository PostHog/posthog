import type { QueryUsageApi } from 'products/event_definitions/frontend/generated/api.schemas'

import { formatQueryUsageChange, queryUsageChange, queryUsageSubtitle } from './queryUsageSummary'

const DAYS = Array.from({ length: 30 }, (_, index) => `2026-03-${String(index + 1).padStart(2, '0')}`)

function usage(total: number, previousTotal: number | null, trackedSince: string | null = null): QueryUsageApi {
    return {
        total,
        previous_total: previousTotal,
        daily: DAYS.map((date) => ({ date, count: 0 })),
        tracked_since: trackedSince,
    }
}

describe('queryUsageSummary', () => {
    test.each([
        ['a rise', usage(150, 100), 50, 'vs. 100 in the 30 days before'],
        ['no previous window', usage(150, null), null, 'In the last 30 days'],
        ['nothing to compare against', usage(5, 0), null, 'vs. 0 in the 30 days before'],
        ['no queries', usage(0, 4), -100, 'Not queried in the last 30 days'],
        ['tracking started recently', usage(7, null, DAYS[27]), null, 'In the last 3 days, since tracking started'],
    ])('summarizes %s', (_, queryUsage, expectedChange, expectedSubtitle) => {
        expect(queryUsageChange(queryUsage)?.value ?? null).toBe(expectedChange)
        expect(queryUsageSubtitle(queryUsage)).toBe(expectedSubtitle)
    })

    test.each([
        [12.4, '+12%'],
        [-5.6, '-6%'],
        [0, '0%'],
    ])('formats a change of %s as %s', (percent, expected) => {
        expect(formatQueryUsageChange(percent)).toBe(expected)
    })
})
