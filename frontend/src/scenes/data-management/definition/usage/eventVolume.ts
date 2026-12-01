import { BaseMathType } from '~/types'

export interface EventVolume {
    /** Days of the 30-day window, oldest first, as returned by the trends query. */
    days: string[]
    events: number[]
    persons: number[]
    total: number
    previousTotal: number | null
    /** Unique persons over the whole 30 days, which is not the sum of the daily uniques. */
    uniquePersons: number
    previousUniquePersons: number | null
}

type TrendResult = Record<string, any>

/** The card's trends series, in query order. Trends results identify a series by this order, not by its math. */
export const EVENT_VOLUME_MATHS = [BaseMathType.TotalCount, BaseMathType.UniqueUsers] as const

function resultFor(
    results: TrendResult[],
    math: (typeof EVENT_VOLUME_MATHS)[number],
    compareLabel?: 'current' | 'previous'
): TrendResult | null {
    const order = EVENT_VOLUME_MATHS.indexOf(math)
    return (
        results.find(
            (result) => result.order === order && (compareLabel === undefined || result.compare_label === compareLabel)
        ) ?? null
    )
}

/** Combines the daily trends query and the compared bold-number query into one card's numbers. */
export function eventVolumeFromResults(daily: TrendResult[], totals: TrendResult[]): EventVolume | null {
    const dailyEvents = resultFor(daily, BaseMathType.TotalCount)
    const dailyPersons = resultFor(daily, BaseMathType.UniqueUsers)
    const currentEvents = resultFor(totals, BaseMathType.TotalCount, 'current')
    const currentPersons = resultFor(totals, BaseMathType.UniqueUsers, 'current')
    if (!dailyEvents || !dailyPersons || !currentEvents || !currentPersons) {
        return null
    }
    const previousEvents = resultFor(totals, BaseMathType.TotalCount, 'previous')
    const previousPersons = resultFor(totals, BaseMathType.UniqueUsers, 'previous')
    return {
        days: dailyEvents.days ?? [],
        events: dailyEvents.data ?? [],
        persons: dailyPersons.data ?? [],
        total: currentEvents.aggregated_value ?? 0,
        previousTotal: previousEvents?.aggregated_value ?? null,
        uniquePersons: currentPersons.aggregated_value ?? 0,
        previousUniquePersons: previousPersons?.aggregated_value ?? null,
    }
}

/** Percent change, or null when the previous value is missing or zero. */
export function percentChange(current: number, previous: number | null): number | null {
    return previous ? ((current - previous) / previous) * 100 : null
}
