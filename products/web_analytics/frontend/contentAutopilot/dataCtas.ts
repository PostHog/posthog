import { dayjs } from 'lib/dayjs'

export type DataCta = 'pageviews' | 'search_console' | 'logs'

export const PAGEVIEWS_RECENT_DAYS = 30

export interface DataSignals {
    /** The `$pageview` definition's last sighting. Undefined while loading, `'missing'` when the project has none. */
    pageviewLastSeenAt: string | null | 'missing' | undefined
    /** Undefined while loading or when the sources could not be read. */
    hasSearchConsole: boolean | undefined
    hasLogs: boolean
}

const hasRecentPageviews = (lastSeenAt: DataSignals['pageviewLastSeenAt'], now: dayjs.Dayjs): boolean | undefined => {
    if (lastSeenAt === undefined) {
        return undefined
    }
    if (lastSeenAt === 'missing') {
        return false
    }
    // A definition from before sightings were recorded has no date, so it counts as recent rather than nagging.
    return lastSeenAt === null || dayjs(lastSeenAt).isAfter(now.subtract(PAGEVIEWS_RECENT_DAYS, 'day'))
}

/** The calls to action for data the project does not send yet. A signal that has not loaded shows nothing. */
export const missingDataCtas = (signals: DataSignals, dismissed: readonly DataCta[], now: dayjs.Dayjs): DataCta[] => {
    const missing: Record<DataCta, boolean> = {
        pageviews: hasRecentPageviews(signals.pageviewLastSeenAt, now) === false,
        search_console: signals.hasSearchConsole === false,
        logs: !signals.hasLogs,
    }
    return (Object.keys(missing) as DataCta[]).filter((cta) => missing[cta] && !dismissed.includes(cta))
}
