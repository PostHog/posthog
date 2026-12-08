import { humanFriendlyDuration } from 'lib/utils/durations'
import { everyCadence } from 'scenes/data-warehouse/saved_queries/PlanFloorClampBanner'

export function scheduleOverrunMessage(intervalSeconds: number, durationSeconds: number): string {
    return `Models set to refresh ${everyCadence(intervalSeconds)} took ${humanFriendlyDuration(durationSeconds, { maxUnits: 2 })} to run, so the next refresh of this model may have been skipped.`
}
