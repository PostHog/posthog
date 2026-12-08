import { everyCadence } from 'scenes/data-warehouse/saved_queries/PlanFloorClampBanner'

export function scheduleOverrunMessage(intervalSeconds: number, skippedRefreshes: number): string {
    const skipped = skippedRefreshes === 1 ? '1 refresh' : `${skippedRefreshes} refreshes`
    const them = skippedRefreshes === 1 ? 'it' : 'them'
    return `The schedule that refreshes this model ${everyCadence(intervalSeconds)} skipped ${skipped}, because the run before ${them} was still going.`
}
