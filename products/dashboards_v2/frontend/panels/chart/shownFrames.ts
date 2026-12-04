import type { DataFrame } from '../../query/queryTypes'
import type { ContentPanel } from '../core/panelSchema'
import type { ChartConfig } from './chartSpec'

// A menu entry is built before the chart's data arrives and outside its component, so it reads the frames from here.
// Keyed by mounted chart too, as a panel can show twice, such as in the grid and a slideshow.
const shownFrames = new WeakMap<ContentPanel<ChartConfig>, Map<object, DataFrame[]>>()
const listeners = new Set<() => void>()

/** The frames the panel's chart last drew, or undefined while it has none, such as before its first result. */
export function shownFramesOf(panel: ContentPanel<ChartConfig>): DataFrame[] | undefined {
    const byChart = shownFrames.get(panel)
    return byChart ? [...byChart.values()].at(-1) : undefined
}

/** Records the frames a mounted chart drew. Call the returned function when the chart stops showing them. */
export function showFrames(panel: ContentPanel<ChartConfig>, chart: object, frames: DataFrame[]): () => void {
    const byChart = shownFrames.get(panel) ?? new Map<object, DataFrame[]>()
    shownFrames.set(panel, byChart)
    byChart.set(chart, frames)
    listeners.forEach((listener) => listener())
    return () => {
        byChart.delete(chart)
        listeners.forEach((listener) => listener())
    }
}

export function onShownFramesChange(listener: () => void): () => void {
    listeners.add(listener)
    return () => {
        listeners.delete(listener)
    }
}
