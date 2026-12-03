import { useContext, useMemo } from 'react'

import { ScatterChart, type ScatterChartConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { PanelHostContext } from '../../../core/panelHostContext'
import { scatterFromFrames } from '../../data/frameShapes'
import { shortTimeFormat } from '../../data/shortTimeFormat'
import { fieldValues } from '../../data/timeSeriesFrames'
import type { NoOptions } from '../../vizTypes'

export function ScatterViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const { timezone } = useContext(PanelHostContext)
    const { series, overTime } = useMemo(() => scatterFromFrames(frames), [frames])
    const config = useMemo((): ScatterChartConfig | undefined => {
        const format =
            overTime &&
            shortTimeFormat(
                frames.flatMap((frame) => fieldValues(frame, 'time')),
                timezone
            )
        return format ? { xAxis: { tickFormatter: format } } : undefined
    }, [frames, overTime, timezone])
    return <ScatterChart series={series} config={config} />
}
