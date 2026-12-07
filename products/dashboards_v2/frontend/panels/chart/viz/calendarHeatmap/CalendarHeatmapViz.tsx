import { useMemo } from 'react'

import { Heatmap, type HeatmapConfig } from '@posthog/quill-charts'

import { calendarFromFrames } from '../../data/frameShapes'
import type { VizProps } from '../../vizTypes'
import type { CalendarHeatmapOptions } from './calendarHeatmapSpec'

const HOURS_PER_TICK = 3

const CONFIG: HeatmapConfig = {
    xTickFormatter: (label, index) => (index % HOURS_PER_TICK === 0 ? label : null),
}

export function CalendarHeatmapViz({ frames, options }: VizProps<CalendarHeatmapOptions>): JSX.Element | null {
    const calendar = useMemo(
        () => calendarFromFrames(frames, options.weekStart ?? 'sunday'),
        [frames, options.weekStart]
    )
    return calendar && <Heatmap {...calendar} config={CONFIG} />
}
