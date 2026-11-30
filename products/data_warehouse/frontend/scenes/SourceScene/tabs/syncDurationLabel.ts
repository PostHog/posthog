import { dayjs } from 'lib/dayjs'
import { humanFriendlyDuration } from 'lib/utils/durations'

import type { ExternalDataJobSerializersApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

/** Duration text for a finished sync run, or null when the run has no end time yet. */
export function syncDurationLabel(
    job: Pick<ExternalDataJobSerializersApi, 'created_at' | 'finished_at'>
): string | null {
    // The jobs poll refreshes only the newest jobs, so an older run can stay "Running" here after
    // it ends. A live elapsed time for that run would keep growing, so unfinished runs show none.
    if (!job.finished_at) {
        return null
    }
    const seconds = Math.max(0, dayjs(job.finished_at).diff(dayjs(job.created_at), 'millisecond') / 1000)
    return humanFriendlyDuration(seconds, { maxUnits: 2 })
}
