import { defineShape } from '../chartTypeDefinition'
import { hasNoTimes, type TimeSeriesData, timeSeriesFromFrames } from '../data/timeSeriesFrames'

export type TimeSeriesShape = TimeSeriesData & {
    interval?: string | null
    /** True when the series come from more than one target, which each sample on their own time steps. */
    severalTargets: boolean
}

export const timeSeriesShape = defineShape<TimeSeriesShape>('Time series', (frames) =>
    hasNoTimes(frames)
        ? null
        : {
              ...timeSeriesFromFrames(frames),
              interval: frames[0]?.meta?.interval,
              severalTargets: new Set(frames.map((frame) => frame.refId)).size > 1,
          }
)
