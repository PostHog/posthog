import type { QueryUsageApi } from 'products/event_definitions/frontend/generated/api.schemas'

/** Percent change vs. the 30 days before, or null when there is nothing to compare against. */
export function queryUsageChange(usage: QueryUsageApi): { value: number } | null {
    if (usage.previous_total == null || usage.previous_total === 0) {
        return null
    }
    return { value: ((usage.total - usage.previous_total) / usage.previous_total) * 100 }
}

/** How many days of the window the counts cover, which is fewer than 30 when tracking started recently. */
export function coveredDays(usage: QueryUsageApi): number {
    const trackedSince = usage.tracked_since
    return trackedSince ? usage.daily.filter((day) => day.date >= trackedSince).length : usage.daily.length
}

export function queryUsageSubtitle(usage: QueryUsageApi): string {
    const days = coveredDays(usage)
    const period = usage.tracked_since
        ? `the last ${days} ${days === 1 ? 'day' : 'days'}, since tracking started`
        : 'the last 30 days'
    if (usage.total === 0) {
        return `Not queried in ${period}`
    }
    if (usage.previous_total != null) {
        return `vs. ${usage.previous_total.toLocaleString()} in the 30 days before`
    }
    return `In ${period}`
}

export function formatQueryUsageChange(percent: number): string {
    const rounded = Math.round(percent)
    return `${rounded > 0 ? '+' : ''}${rounded}%`
}
