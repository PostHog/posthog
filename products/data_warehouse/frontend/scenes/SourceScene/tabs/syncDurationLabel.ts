import { Dayjs, dayjs } from 'lib/dayjs'
import { humanFriendlyDuration } from 'lib/utils/durations'

import { ExternalDataJobStatus } from '~/types'

import { ExternalDataJobSerializersApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

/** Duration text for a sync run, or null when the run has no end time and is not running. */
export function syncDurationLabel(
    job: Pick<ExternalDataJobSerializersApi, 'status' | 'created_at' | 'finished_at'>,
    now: Dayjs = dayjs()
): string | null {
    const startedAt = dayjs(job.created_at)
    const endedAt = job.finished_at ? dayjs(job.finished_at) : job.status === ExternalDataJobStatus.Running ? now : null
    if (!endedAt) {
        return null
    }
    const seconds = Math.max(0, endedAt.diff(startedAt, 'millisecond') / 1000)
    const duration = humanFriendlyDuration(seconds, { maxUnits: 2 })
    return job.finished_at ? duration : `${duration} so far`
}
