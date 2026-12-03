import { useContext, useMemo } from 'react'

import { SlopeChart } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { PanelHostContext } from '../../../core/panelHostContext'
import { slopeFromFrames } from '../../data/frameShapes'
import { shortTimeFormat } from '../../data/shortTimeFormat'
import type { NoOptions } from '../../vizTypes'

export function SlopeViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const { timezone } = useContext(PanelHostContext)
    const { labels, series } = useMemo(() => {
        const slope = slopeFromFrames(frames)
        const format = shortTimeFormat(slope.labels, timezone)
        return { ...slope, labels: format ? slope.labels.map(format) : slope.labels }
    }, [frames, timezone])
    return <SlopeChart labels={labels} series={series} />
}
