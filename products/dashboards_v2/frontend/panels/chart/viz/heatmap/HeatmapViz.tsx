import { useContext, useMemo } from 'react'

import { Heatmap, type HeatmapConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { PanelHostContext } from '../../../core/panelHostContext'
import { heatmapFromFrames } from '../../data/frameShapes'
import { shortTimeFormat } from '../../data/shortTimeFormat'
import type { NoOptions } from '../../vizTypes'

const MAX_TIME_TICKS = 6

// The heatmap draws its labels as plain text with no room to spare, so only every few columns gets one.
function timeTickFormatter(xLabels: string[], timezone: string | undefined): HeatmapConfig['xTickFormatter'] {
    const format = shortTimeFormat(xLabels, timezone)
    if (!format) {
        return undefined
    }
    const step = Math.ceil(xLabels.length / MAX_TIME_TICKS)
    return (label, index) => (index % step === 0 ? format(label) : null)
}

export function HeatmapViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const { timezone } = useContext(PanelHostContext)
    const { xLabels, yLabels, cells } = useMemo(() => heatmapFromFrames(frames), [frames])
    const config = useMemo(() => ({ xTickFormatter: timeTickFormatter(xLabels, timezone) }), [xLabels, timezone])
    return <Heatmap xLabels={xLabels} yLabels={yLabels} cells={cells} config={config} />
}
