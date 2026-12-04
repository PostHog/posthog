import type { DataFrame } from '../../../query/queryTypes'
import { hasNoValues } from '../ChartPanel'
import type { VizDefinition } from '../vizTypes'

/** The chart's frames when this kind of chart can draw them. Without them, a preview draws sample data. */
export function drawableFrames(
    viz: VizDefinition,
    frames: DataFrame[] | undefined,
    options: unknown
): DataFrame[] | undefined {
    const isEmpty = viz.isEmpty ?? hasNoValues
    return frames && !isEmpty(frames, options) ? frames : undefined
}
