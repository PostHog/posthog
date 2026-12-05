import { dayjs } from 'lib/dayjs'
import { dateStringToDayJs } from 'lib/utils/dateFilters'

import type { ObservationStatsApi } from '../generated/api.schemas'

export interface ObservationStatusStats {
    total: number
    succeeded: number
    failed: number
    ineligible: number
    inFlight: number
}

export function deriveObservationStatusStats(stats: ObservationStatsApi | null): ObservationStatusStats {
    if (!stats) {
        return { total: 0, succeeded: 0, failed: 0, ineligible: 0, inFlight: 0 }
    }
    const c = stats.status_counts
    return {
        total: c.total,
        succeeded: c.succeeded,
        failed: c.failed,
        ineligible: c.ineligible,
        inFlight: c.in_flight,
    }
}

export function availableTagsFromStats(stats: ObservationStatsApi | null): string[] {
    return stats?.available_tags ?? []
}

export function daysFromDateRange(dateFrom: string | null, dateTo: string | null): number {
    if (!dateFrom) {
        return 14
    }
    const from = dateFrom === 'all' ? dayjs().subtract(1, 'year') : dateStringToDayJs(dateFrom)
    if (!from) {
        return 14
    }
    const to = (dateTo && dateTo !== 'all' ? dateStringToDayJs(dateTo) : null) ?? dayjs()
    return Math.max(1, to.diff(from, 'day'))
}
