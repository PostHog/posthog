import { useMemo } from 'react'

import { PieChart } from '@posthog/quill-charts'

import { categoriesFromFrames } from '../../data/frameShapes'
import type { NoOptions, VizProps } from '../../vizTypes'

export function PieViz({ frames, onItemClick }: VizProps<NoOptions>): JSX.Element {
    const series = useMemo(() => categoriesFromFrames(frames), [frames])
    return (
        <PieChart
            series={series}
            onSliceClick={
                onItemClick &&
                (({ series, value }) =>
                    onItemClick({ label: series.label, value, labels: series.meta as Record<string, string> }))
            }
        />
    )
}
