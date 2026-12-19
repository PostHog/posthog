import type { QueryUsageApi } from 'products/event_definitions/frontend/generated/api.schemas'

/** Percent change vs. the 30 days before, or null when there is nothing to compare against. */
export function queryUsageChange(usage: QueryUsageApi): { value: number } | null {
    if (usage.previous_total == null || usage.previous_total === 0) {
        return null
    }
    return { value: ((usage.total - usage.previous_total) / usage.previous_total) * 100 }
}

export function queryUsageSubtitle(usage: QueryUsageApi): string {
    if (usage.total === 0) {
        return 'Not queried in the last 30 days'
    }
    if (usage.previous_total != null) {
        return `vs. ${usage.previous_total.toLocaleString()} in the 30 days before`
    }
    return 'In the last 30 days'
}

export function formatQueryUsageChange(percent: number): string {
    const rounded = Math.round(percent)
    return `${rounded > 0 ? '+' : ''}${rounded}%`
}
