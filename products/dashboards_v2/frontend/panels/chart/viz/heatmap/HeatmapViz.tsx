import { useMemo } from 'react'

import { Heatmap, type HeatmapConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { heatmapFromFrames } from '../../data/frameShapes'
import { timeOf } from '../../data/timeSeriesFrames'
import type { NoOptions } from '../../vizTypes'

const MAX_TIME_TICKS = 6
const DAY_FORMAT = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' })

// The heatmap draws its labels as plain text, so ISO times need shortening or only one fits.
function timeTickFormatter(xLabels: string[]): HeatmapConfig['xTickFormatter'] {
    if (xLabels.length === 0 || !xLabels.every((label) => Number.isFinite(timeOf(label)))) {
        return undefined
    }
    const step = Math.ceil(xLabels.length / MAX_TIME_TICKS)
    return (label, index) => (index % step === 0 ? DAY_FORMAT.format(timeOf(label)) : null)
}

export function HeatmapViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const { xLabels, yLabels, cells } = useMemo(() => heatmapFromFrames(frames), [frames])
    const config = useMemo(() => ({ xTickFormatter: timeTickFormatter(xLabels) }), [xLabels])
    return <Heatmap xLabels={xLabels} yLabels={yLabels} cells={cells} config={config} />
}
