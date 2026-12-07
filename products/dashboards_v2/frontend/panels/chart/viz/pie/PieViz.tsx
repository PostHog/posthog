import { useMemo } from 'react'

import { PieChart } from '@posthog/quill-charts'

import { clickFromSeries } from '../../chartClick'
import { categoriesFromFrames } from '../../data/frameShapes'
import { useSharedCategoryColors } from '../../data/useTimeSeriesChart'
import type { NoOptions, VizProps } from '../../vizTypes'

export function PieViz({ frames, onItemClick }: VizProps<NoOptions>): JSX.Element {
    const series = useSharedCategoryColors(useMemo(() => categoriesFromFrames(frames), [frames]))
    return (
        <PieChart
            series={series}
            onSliceClick={onItemClick && (({ series, value }) => onItemClick(clickFromSeries(series, value)))}
        />
    )
}
