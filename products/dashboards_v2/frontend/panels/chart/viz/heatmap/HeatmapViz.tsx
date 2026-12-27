import { useMemo } from 'react'

import { Heatmap, type HeatmapConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { usePreviewFrames } from '../../chartPreviewContext'
import { heatmapFromFrames } from '../../data/frameShapes'
import { timeOf } from '../../data/timeSeriesFrames'
import type { NoOptions } from '../../vizTypes'

const MAX_TIME_TICKS = 6
const DAY_FORMAT = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' })
const HOUR_FORMAT = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit', timeZone: 'UTC' })

// The heatmap draws its labels as plain text, so ISO times need shortening or only one fits.
function timeTickFormatter(xLabels: string[]): HeatmapConfig['xTickFormatter'] {
    if (xLabels.length === 0 || !xLabels.every((label) => Number.isFinite(timeOf(label)))) {
        return undefined
    }
    // Columns within one day would all read as the same date, so they show the hour instead.
    const days = new Set(xLabels.map((label) => DAY_FORMAT.format(timeOf(label))))
    const format = days.size === 1 ? HOUR_FORMAT : DAY_FORMAT
    const step = Math.ceil(xLabels.length / MAX_TIME_TICKS)
    return (label, index) => (index % step === 0 ? format.format(timeOf(label)) : null)
}

export function HeatmapViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const drawn = usePreviewFrames(frames)
    const { xLabels, yLabels, cells } = useMemo(() => heatmapFromFrames(drawn), [drawn])
    const config = useMemo(() => ({ xTickFormatter: timeTickFormatter(xLabels) }), [xLabels])
    return <Heatmap xLabels={xLabels} yLabels={yLabels} cells={cells} config={config} />
}
