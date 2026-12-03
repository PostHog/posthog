import { useMemo } from 'react'

import { ProportionBar } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { categoriesFromFrames } from '../../data/frameShapes'
import { useSharedCategoryColors } from '../../data/useTimeSeriesChart'
import type { NoOptions } from '../../vizTypes'

export function ProportionViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const series = useSharedCategoryColors(useMemo(() => categoriesFromFrames(frames), [frames]))
    return <ProportionBar series={series} />
}
