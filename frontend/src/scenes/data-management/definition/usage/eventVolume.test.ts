import { BaseMathType } from '~/types'

import { EVENT_VOLUME_MATHS, eventVolumeFromResults } from './eventVolume'

const DAYS = ['2026-03-30', '2026-03-31']

function result(math: (typeof EVENT_VOLUME_MATHS)[number], extra: Record<string, unknown>): Record<string, unknown> {
    return { order: EVENT_VOLUME_MATHS.indexOf(math), ...extra }
}

describe('eventVolumeFromResults', () => {
    it('takes the daily lines from the daily query and the totals from the current compare results', () => {
        const daily = [
            result(BaseMathType.TotalCount, { days: DAYS, data: [10, 4] }),
            result(BaseMathType.UniqueUsers, { days: DAYS, data: [3, 2] }),
        ]
        const totals = [
            result(BaseMathType.TotalCount, { compare_label: 'previous', aggregated_value: 7 }),
            result(BaseMathType.UniqueUsers, { compare_label: 'previous', aggregated_value: 5 }),
            result(BaseMathType.TotalCount, { compare_label: 'current', aggregated_value: 14 }),
            // Fewer than the 5 daily uniques added up, because one person came back.
            result(BaseMathType.UniqueUsers, { compare_label: 'current', aggregated_value: 4 }),
        ]

        expect(eventVolumeFromResults(daily, totals)).toEqual({
            days: DAYS,
            events: [10, 4],
            persons: [3, 2],
            total: 14,
            previousTotal: 7,
            uniquePersons: 4,
            previousUniquePersons: 5,
        })
    })

    it('has nothing to show when a series is missing', () => {
        expect(eventVolumeFromResults([], [])).toBeNull()
    })
})
